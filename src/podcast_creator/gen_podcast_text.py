import json
import os
import requests
import re
import csv

import dotenv
from google import genai
from google.genai import types

from podcast_creator.logger import logger
from podcast_creator.config import Configuration

from podcast_creator.gen_podcast_text_sectioned import (
    SECTIONED_MODE_THRESHOLD_WORDS,
    OutlineGenerationError,
    find_incomplete_lines,
    flatten_script_lines,
    generate_podcast_text_sectioned,
    parse_script_json,
    repair_truncated_duplicate_lines,
)
from podcast_creator.hebrew_gender_nikud import apply_gender_nikud
from podcast_creator.templates import render_template

dotenv.load_dotenv()

WORDS_PER_MINUTE = int(os.getenv('WORDS_PER_MINUTE'))

# Hard ceiling on max_output_tokens for gemini-2.5 / 3.x. Values above this are silently
# clamped by the API, so escalating past it just burns retries without adding room.
MAX_OUTPUT_TOKENS_CAP = 65536

# Thinking tokens count against max_output_tokens, so the budget must cover the model's
# reasoning as well as the script. Measured peak on real episodes was ~14.5k thinking tokens.
THINKING_HEADROOM_TOKENS = 20000

# A target this small means the source text is effectively empty (typically a page fetch that
# returned nothing), so generating would only burn retries on a script that can't hit the range.
MIN_TARGET_WORD_COUNT = 50

# Without an explicit schema the model finishes the script but regularly botches the closing
# JSON delimiters, which costs a full retry. Declaring the schema makes the structure reliable.
PODCAST_SCRIPT_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "script_lines": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "speaker": {"type": "STRING"},
                    "line": {"type": "STRING"},
                },
                "required": ["speaker", "line"],
            },
        }
    },
    "required": ["script_lines"],
}

def add_diactritics(podcast_text):
    """Add Hebrew diacritics (nikud) using the Nakdan API."""
    logger.info("Adding diacritics to podcast text...")

    try:
        url = "https://nakdan-u1-0.loadbalancer.dicta.org.il/api"

        headers = {
            'Accept': '*/*',
            'Accept-Language': 'en-US,en;q=0.9,he;q=0.8,ru;q=0.7',
            'Cache-Control': 'no-cache',
            'Connection': 'keep-alive',
            'Content-Type': 'text/plain;charset=UTF-8',
            'Origin': 'https://nakdanpro.dicta.org.il',
            'Pragma': 'no-cache',
            'Referer': 'https://nakdanpro.dicta.org.il/',
            'Sec-Fetch-Dest': 'empty',
            'Sec-Fetch-Mode': 'cors',
            'Sec-Fetch-Site': 'same-site',
            'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36'
        }

        payload = {
            "task": "nakdan",
            "data": podcast_text,
            "addmorph": True,
            "keepqq": False,
            "matchpartial": True,
            "nodageshdefmem": False,
            "patachma": True,
            "keepmetagim": True,
            "genre": "modern",
            "useTokenization": True,
            "userData": "gave permission"
        }

        response = requests.post(url, headers=headers, data=json.dumps(payload), verify=False)
        response.raise_for_status()

        result = response.json()

        # Reconstruct the text with diacritics
        text_with_diacritics = ""
        for item in result.get("data", []):
            nakdan_data = item.get("nakdan", {})
            options = nakdan_data.get("options", [])

            # If there are options, use the first one (best choice)
            if options:
                text_with_diacritics += options[0].get("w", item.get("str", ""))
            else:
                # For separators (spaces, punctuation), use the original string
                text_with_diacritics += item.get("str", "")

        logger.info("Successfully added diacritics to podcast text")
        return text_with_diacritics

    except Exception as e:
        logger.error(f"Error adding diacritics: {e}")
        logger.info("Returning original text without diacritics")
        return podcast_text

def apply_translations(podcast_text, configuration):
    # --- Apply translations from translations.csv ---
    translations_path = os.path.join(os.path.dirname(__file__), 'translations.csv')
    if os.path.exists(translations_path):
        translations_3col = []
        with open(translations_path, encoding='utf-8') as csvfile:
            reader = csv.reader(csvfile)
            for row in reader:
                if len(row) == 3:
                    src, tgt, gender = row
                    if gender.strip() == "":
                        src = src.lstrip('\ufeff')
                        pattern = r'(?<!\w)' + re.escape(src) + r'(?!\w)'
                        podcast_text = re.sub(pattern, tgt, podcast_text)
                    else:
                        src, tgt, gender = row
                        translations_3col.append((src.lstrip('\ufeff'), tgt, gender.strip().lower()))
        # Now process 3-column translations line by line
        lines = podcast_text.splitlines()
        for i, line in enumerate(lines):
            for src, tgt, gender in translations_3col:
                if gender == "male" and line.startswith(configuration.man_speaker_name + ":"):
                    pattern = r'(?<!\w)' + re.escape(src) + r'(?!\w)'
                    lines[i] = re.sub(pattern, tgt, lines[i])
                elif gender == "female" and line.startswith(configuration.woman_speaker_name + ":"):
                    pattern = r'(?<!\w)' + re.escape(src) + r'(?!\w)'
                    lines[i] = re.sub(pattern, tgt, lines[i])
        podcast_text = "\n".join(lines)
    return podcast_text

def cleanup_text(podcast_text: str, configuration: Configuration):
    logger.info(f"Cleaning up text. podcast_text: {podcast_text}")
    if podcast_text.startswith("("):
        podcast_text = podcast_text.split("\n", 1)[1].strip()
    podcast_text = podcast_text.strip().replace("**", "")
    podcast_text = podcast_text.replace("עדכוני טכנולוגיה", configuration.podcast_name)
    podcast_text = podcast_text.replace("יוּבָב:", f"{configuration.man_speaker_name}:")
    podcast_text = re.sub("<[^>]+>", "", podcast_text)  # Remove HTML tags
    podcast_text = podcast_text.replace("(Outro music begins)", "")
    podcast_text = podcast_text.replace("(Podcast intro music fades in and then fades to a background hum)", "")
    podcast_text = podcast_text.replace("(Podcast outro music fades in)", "")
    podcast_text = podcast_text.replace("(Podcast intro music fades in and then fades to background)", "")
    podcast_text = re.sub("^[\n]+", "", podcast_text)  # Remove empty lines
    podcast_text = re.sub("\n\n", "\n", podcast_text)
    if not podcast_text.startswith(configuration.man_speaker_name) and \
       not podcast_text.startswith(configuration.woman_speaker_name):
        podcast_text = configuration.man_speaker_name + ": " + podcast_text
    podcast_text = re.sub(rf'(?<!^)(?<!\n)({configuration.man_speaker_name}:|{configuration.woman_speaker_name}:)', r'\n\1', podcast_text)
    logger.info(f"Cleaned up text. podcast_text: {podcast_text}")
    return podcast_text

def count_words(content: list) -> int:
    count = 0
    for line in content:
        count += len(line.split())
    return count

def generate_podcast_text(configuration: Configuration):
    logger.info(f"Generating podcast text for episode {configuration.episode_number} with title '{configuration.episode_title}'")

    logger.info(f"episode_length: {configuration.episode_length}")
    target_word_count = count_words(configuration.episode_contents)
    if configuration.episode_length != -1:
        target_word_count = int(int(configuration.episode_length) * int(WORDS_PER_MINUTE))
    else:
        if target_word_count > 4200:
            target_word_count = 4200

    logger.info(f"Target word count: {target_word_count}")
    if target_word_count < MIN_TARGET_WORD_COUNT:
        raise ValueError(
            f"Target word count {target_word_count} is below {MIN_TARGET_WORD_COUNT} "
            f"(source has {count_words(configuration.episode_contents)} words, "
            f"episode_length={configuration.episode_length}); the source content is "
            f"probably empty or failed to load")
    min_n_words = int(target_word_count * 0.85)
    max_n_words = int(target_word_count * 1.15)

    with open(configuration.episode_folder / "podcast_content.txt", "w", encoding="utf-8") as f:
        f.write('\n'.join(configuration.episode_contents))

    # Above the threshold a single response cannot reach the target (the model stops at
    # ~4-5k words regardless of instructions), so the episode is generated as an outline
    # plus one call per section instead.
    if target_word_count > SECTIONED_MODE_THRESHOLD_WORDS:
        try:
            podcast_text = generate_podcast_text_sectioned(
                configuration, target_word_count, min_n_words, max_n_words)
            return finalize_podcast_text(podcast_text, configuration, min_n_words, max_n_words)
        except OutlineGenerationError as e:
            logger.error(f"Sectioned generation failed ({e}). Falling back to single-shot "
                         f"generation, which will likely land short of the target.")

    # Calculate the required output-token budget. Measured on real Hebrew episodes, the
    # script itself costs 2.8-3.4 tokens per word including the JSON scaffolding; the
    # thinking headroom is added on top because both share the same budget.
    tokens_per_word = 3.5 if configuration.output_language == "hebrew" else 2.0
    estimated_tokens = min(int(max_n_words * tokens_per_word) + THINKING_HEADROOM_TOKENS,
                           MAX_OUTPUT_TOKENS_CAP)

    two_hosts = len(configuration.hosts) > 1
    source_material = "\n".join(line for line in configuration.episode_contents if line)
    prompt = render_template(
        configuration.template_for_podcast_generation,
        language=configuration.output_language,
        two_hosts=two_hosts,
        episode_in_series=configuration.episode_number != -1,
        man_speaker=configuration.man_speaker_name,
        woman_speaker=configuration.woman_speaker_name,
        speaker=configuration.man_speaker_name if configuration.hosts[0].lower() == "male"
                else configuration.woman_speaker_name,
        host1=configuration.hosts[0],
        host2=configuration.hosts[1] if two_hosts else configuration.hosts[0],
        podcast_name=configuration.podcast_name,
        episode_number=configuration.episode_number,
        min_n_words=min_n_words,
        target_n_words=target_word_count,
        max_n_words=max_n_words,
        source_material=source_material,
    )

    with open(configuration.episode_folder / "podcast_input.txt", "w", encoding="utf-8") as f:
        f.write(prompt)

    client = genai.Client(
        api_key=os.environ.get("GEMINI_API_KEY"),
    )

    # The source material is already rendered into the template, so it is NOT appended
    # again as extra parts - doing that used to send the whole article twice.
    parts = [types.Part.from_text(text=prompt)]

    # Benchmarked against a real episode prompt: this was the only model that cleared the
    # word-count minimum on every run, and it produced the shortest lines (most turn-taking).
    model = "gemini-3.1-pro-preview"

    contents = [
        types.Content(
            role="user",
            parts=parts,
        ),
    ]

    generate_content_config = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=PODCAST_SCRIPT_SCHEMA,
        temperature=0.8,  # Higher temperature for more elaboration
        max_output_tokens=estimated_tokens,
        # Thinking tokens come out of max_output_tokens; capping them at the headroom that
        # was added on top guarantees the script's own share of the budget stays intact.
        thinking_config=types.ThinkingConfig(thinking_budget=THINKING_HEADROOM_TOKENS),
    )

    logger.info(f"Starting generation with max_output_tokens={estimated_tokens}")
    logger.info(f"Target: {min_n_words}-{max_n_words} words")

    # Use the retry logic
    podcast_text = generate_podcast_text_with_retry(
        client=client,
        model=model,
        contents=contents,
        generate_content_config=generate_content_config,
        configuration=configuration,
        min_words=min_n_words,
        max_words=max_n_words,
        max_retries=10,
    )

    return finalize_podcast_text(podcast_text, configuration, min_n_words, max_n_words)

def finalize_podcast_text(podcast_text: str, configuration: Configuration,
                          min_n_words: int, max_n_words: int):
    """Shared tail of both generation paths: verify, save, clean up, translate."""
    final_word_count = len(podcast_text.split())
    is_complete = verify_text_completeness(podcast_text)

    logger.info(f"\n{'=' * 60}")
    logger.info(f"FINAL RESULTS:")
    logger.info(f"Word count: {final_word_count} (target: {min_n_words}-{max_n_words})")
    logger.info(f"Percentage of target: {(final_word_count / min_n_words) * 100:.1f}%")
    logger.info(f"Text complete: {is_complete}")
    logger.info(f"{'=' * 60}\n")

    if not is_complete:
        logger.info("WARNING: Text may be incomplete!")

    if final_word_count < min_n_words * 0.85:
        logger.info(f"WARNING: Word count significantly below target!")

    logger.info(f"podcast text: {podcast_text[:100]}")

    with open(configuration.episode_folder / "podcast_text_original.txt", "w", encoding="utf-8") as f:
        f.write(podcast_text)
    podcast_text = cleanup_text(podcast_text, configuration)
    podcast_text = apply_translations(podcast_text, configuration)
    if configuration.output_language == "hebrew":
        # Hebrew second person is ambiguous in writing, so the gender of every "you" is resolved
        # from context and written into the nikud before the text reaches TTS. Unlike the
        # whole-script add_diactritics() below, this touches only the handful of ambiguous words,
        # which keeps the character count - and so the number of TTS chunks - essentially the same.
        podcast_text = apply_gender_nikud(podcast_text, configuration)
    with open(configuration.episode_folder / "podcast_text.txt", "w", encoding="utf-8") as f:
        f.write(podcast_text)

    logger.info(f"Created podcast text from {podcast_text[:100]}... (length: {len(podcast_text)})")
    return podcast_text

def generate_podcast_text_with_retry(client, model, contents, generate_content_config, configuration: Configuration,
                                     min_words, max_words, max_retries=3):
    """Generate podcast text with truncation detection and retry logic."""

    best_match = ""
    best_distance = float("inf")
    cap_truncations = 0
    for attempt in range(max_retries):
        num_chunks = 0
        podcast_text = ""
        finish_reason = None
        last_logged_word_count = 0

        try:
            for chunk in client.models.generate_content_stream(
                    model=model,
                    contents=contents,
                    config=generate_content_config,
            ):
                num_chunks += 1
                if chunk and chunk.text:
                    podcast_text += chunk.text

                    # Log progress every 500 words
                    current_word_count = len(podcast_text.split())
                    if current_word_count - last_logged_word_count >= 500:
                        logger.info(f"Progress: {current_word_count} words generated...")
                        last_logged_word_count = current_word_count

                # Check if we have candidates with finish_reason
                if hasattr(chunk, 'candidates') and chunk.candidates:
                    candidate = chunk.candidates[0]
                    if hasattr(candidate, 'finish_reason'):
                        finish_reason = candidate.finish_reason

        except Exception as e:
            logger.error(f"Error during generation attempt {attempt + 1}: {e}")
            if attempt < max_retries - 1:
                continue
            else:
                raise

        logger.info(f"Attempt {attempt + 1}: finish_reason={finish_reason}")

        # Check for truncation
        if finish_reason == "MAX_TOKENS" or str(finish_reason) == "FinishReason.MAX_TOKENS":
            if generate_content_config.max_output_tokens >= MAX_OUTPUT_TOKENS_CAP:
                # Re-rolling the identical request cannot help; the budget is already at the
                # model cap. Two identical truncations prove it is structural, so stop.
                cap_truncations += 1
                logger.error(f"Output truncated at the {MAX_OUTPUT_TOKENS_CAP} token model cap. "
                             f"Raising the limit further has no effect - shorten the episode instead.")
                if cap_truncations >= 2:
                    logger.error("Truncated at the model cap twice; aborting retries.")
                    break
                continue
            generate_content_config.max_output_tokens = min(
                int(generate_content_config.max_output_tokens * 1.5), MAX_OUTPUT_TOKENS_CAP)
            logger.warning(f"Output was truncated (MAX_TOKENS reached). "
                           f"Retrying with max_output_tokens={generate_content_config.max_output_tokens}...")
            continue

        try:
            script_lines = parse_script_json(podcast_text)
        except ValueError as e:
            logger.error(f"Output content is not a valid script: {e}")
            logger.error(f"Output content is not a valid script: {podcast_text}")
            continue
        script_lines = repair_truncated_duplicate_lines(script_lines)
        incomplete_lines = find_incomplete_lines(script_lines)
        podcast_text = flatten_script_lines(script_lines)

        # Check if generation completed successfully
        word_count = len(podcast_text.split())
        is_complete = verify_text_completeness(podcast_text)

        logger.info(f"Generated {word_count} words, complete={is_complete}, "
                    f"incomplete_lines={len(incomplete_lines)}")

        # Score the attempt by how far it falls outside the target range. Overshooting is
        # a miss in exactly the way undershooting is, so the closest attempt wins rather
        # than the longest one. An incomplete attempt is kept as a heavily penalized
        # fallback: a truncated script still beats returning an empty one when nothing
        # better ever arrives.
        if word_count < min_words:
            distance = min_words - word_count
        elif word_count > max_words:
            distance = word_count - max_words
        else:
            distance = 0
        score = distance if is_complete else distance + 100000
        # A line cut mid-sentence that the truncated-duplicate repair could not fix would
        # reach the audio as a broken sentence, so it costs a retry just like an
        # incomplete ending does.
        if incomplete_lines:
            score += 100000

        if score < best_distance:
            best_distance = score
            best_match = podcast_text

        # Check if text ends properly
        if not is_complete:
            logger.warning(f"Text appears incomplete (doesn't end with proper punctuation). Retrying...")
            continue
        if incomplete_lines:
            logger.warning(f"{len(incomplete_lines)} line(s) end mid-sentence, e.g. "
                           f"...{incomplete_lines[0][-60:]!r}. Retrying...")
            continue

        if distance == 0:
            logger.info(f"Successfully generated {word_count} words (target {min_words}-{max_words})")
            return podcast_text

        if word_count < min_words:
            logger.warning(f"Word count too low ({word_count} < {min_words}). Retrying...")
        else:
            logger.warning(f"Word count too high ({word_count} > {max_words}). Retrying...")

    # If we exhausted retries, return the attempt that came closest to the range. An empty
    # best_match means not a single attempt parsed - raising beats returning an empty script
    # that would flow into TTS and publish a silent episode.
    if not best_match:
        raise RuntimeError(f"All {max_retries} generation attempts failed to produce a script")
    best_match_word_count = len(best_match.split())
    logger.warning(f"Exhausted {max_retries} retries. Returning closest attempt with "
                   f"{best_match_word_count} words ({best_distance % 100000} words outside "
                   f"the {min_words}-{max_words} range)")
    return best_match

def verify_text_completeness(text):
    """Verify that text ends with a complete sentence."""
    if not text:
        return False

    text = text.strip()

    # Check if ends with sentence-ending punctuation
    if text[-1] in '.!?':
        return True

    # Hebrew/RTL punctuation
    if text[-1] in '"\'"':
        if len(text) > 1 and text[-2] in '.!?':
            return True

    # Check for common closing markers
    closing_patterns = ['!', '?', '.', '...']
    for pattern in closing_patterns:
        if text.endswith(pattern):
            return True

    return False

def main():
    from pathlib import Path as p
    #with open("c:\\temp\\podcast_text_original.txt", "r", encoding="utf-8") as f:
    ep_folder = p(f"/tmp/ep/")
    with open(r"c:\tmp\\ep\podcast_content.txt", "r", encoding="utf-8") as f:
        podcast_text = f.read()
    configuration = Configuration("hebrew")
    configuration.episode_contents = podcast_text
    configuration.episode_length = 60
    configuration.set_episode_details(episode_number="465", episode_title=f"פרק 465 - עסקת ורוניס, הוונדר של וונדרפול, וגל הפיטורים",
                                      episode_description="""<div dir="rtl"><h3>ורוניס בדרך לאקזיט, גיוסי ענק ופיטורים בפייפאל ואובר</h3><br><br><a href="https://www.calcalist.co.il/calcalistech/article/syhncxldgx">דיווח: חברת הסייבר הישראלית ורוניס במגעים להימכר ל-Proofpoint האמריקאית | כלכליסט</a><br><a href="https://www.calcalist.co.il/calcalistech/article/bkcxi0hugl">"הדבר האחרון שצריך עכשיו הוא להאט": בליץ גיוסי ענק של מיליארד דולר ביממה | כלכליסט</a><br><a href="https://www.calcalist.co.il/calcalistech/article/h1nxwnbdge">אפוויינד גייסה 300 מיליון דולר לפי שווי של 3.8 מיליארד | כלכליסט</a><br><a href="https://www.calcalist.co.il/calcalistech/article/s1vu79hozg">התייעלות באובר: 10% מכוח האדם יקוצץ לטובת המוניות האוטונומיות | כלכליסט</a><br><a href="https://www.calcalist.co.il/calcalistech/article/hjdh0fbdfg">גיוס ענק של 165 מיליון דולר ל-Lyte: אביגדור וילנץ מונה ליו"ר | כלכליסט</a><br><a href="https://www.calcalist.co.il/calcalistech/article/hykq7krofl">חברת IVIX מפטרת כ-10% מהעובדים ומשיקה חוקר AI פיננסי | כלכליסט</a><br><a href="https://www.calcalist.co.il/calcalistech/article/s1284psdgx">גם ליאור סושרד ואסי כהן השקיעו: סטארט-אפ הסייבר שגייס 27 מיליון דולר | כלכליסט</a><br><a href="https://www.calcalist.co.il/calcalistech/article/byl41dhofe">סטארט־אפ הרחפנים שנולד מהמלחמה ונקרא על שם האח שנפל גייס 41 מיליון דולר | כלכליסט</a><br><a href="https://www.themarker.com/technation/2026-09-02/ty-article/000001a0-61e4-d234-aff2-71fd52bc0000?utm_source=App_Share&utm_medium=iOS_Native">חברת פייפאל מפטרת 20%-25% מהעובדים בישראל - TechNation - TheMarker</a><br><a href="https://www.themarker.com/technation/2026-09-02/ty-article/.highlight/000001a0-61d4-d822-a3b8-73dfec1c0000?utm_source=App_Share&utm_medium=iOS_Native">השווי קפץ ל–5 מיליארד דולר: חברת ה–AI הישראלית וונדרפול גייסה 550 מיליון ד' - TechNation - TheMarker</a><br></div><!--chapters--><br>
(00:00:00) - ורוניס במגעים להימכר ל-Proofpoint<br>
(00:04:00) - בליץ גיוסי ענק של מיליארד דולר ביממה<br>
(00:05:06) - וונדרפול גייסה 550 מיליון דולר<br>
(00:08:15) - אפוויינד גייסה 300 מיליון דולר<br>
(00:10:11) - גיוס ענק של 165 מיליון דולר ל-Lyte<br>
(00:12:24) - סטארט-אפ הסייבר האסקיז גייס 27 מיליון דולר<br>
(00:14:18) - סטארט-אפ הרחפנים איתן גייס 41 מיליון דולר<br>
(00:16:54) - התייעלות באובר: קיצוץ 10% מכוח האדם<br>
(00:18:39) - פייפאל מפטרת עובדים בישראל<br>
(00:20:17) - IVIX מפטרת עובדים ומשיקה חוקר AI<br>
""")
    configuration.episode_folder = ep_folder
    configuration.hosts = ['male', 'female']
    configuration.podcast_name = "עִדְכּוּנֵי טֶכְנוֹלוֹגְיָה"
    configuration.set_prompts(is_single_url=True)
    podcast_text = generate_podcast_text(configuration)

    podcast_text = apply_translations(podcast_text, configuration)
    print(podcast_text)
    #
    #
    # ep_folder = p(f"/tmp/ep/")
    # ep_folder.mkdir(parents=True, exist_ok=True)
    # configuration = Configuration("hebrew")
    # configuration.set_episode_details(episode_number="281", episode_title=f"title",
    #                                   episode_description="עדכונים על מטהורס")
    # configuration.episode_folder = ep_folder
    # configuration.hosts = ['male', 'female']
    # configuration.podcast_name = "עִדְכּוּנֵי טֶכְנוֹלוֹגְיָה"
    # with open(f"/tmp/original_content.txt", "r", encoding="utf-8") as f:
    #     article_text = f.readlines()
    #     configuration.episode_contents = article_text
    # configuration.set_prompts(is_single_url=True)
    # podcast_text = generate_podcast_text(configuration)
    # print(f"Podcast text for episode: {podcast_text[:100]}... (length: {len(podcast_text)})")
    #
    # for ep_num in range(200, 248):
    #     try:
    #         ep_folder = p(f"/tmp/ep/{ep_num}/")
    #         ep_folder.mkdir(parents=True, exist_ok=True)
    #         configuration = Configuration("hebrew")
    #         configuration.set_episode_details(episode_number=ep_num, episode_title=f"מטהורס {ep_num}", episode_description="עדכונים על מטהורס")
    #         configuration.episode_folder = ep_folder
    #         configuration.hosts = ['male', 'female']
    #         configuration.podcast_name = "עִדְכּוּנֵי טֶכְנוֹלוֹגְיָה"
    #         with open(f"/Users/meirt/Dropbox/tech_podcast_hebrew/Episode_{ep_num}/podcast_content.txt", "r", encoding="utf-8") as f:
    #             article_text = f.readlines()
    #             configuration.episode_contents = article_text
    #         configuration.set_prompts(is_single_url=True)
    #         podcast_text = generate_podcast_text(configuration)
    #         print(f"Podcast text for episode {ep_num}: {podcast_text[:100]}... (length: {len(podcast_text)})")
    #     except Exception as e:
    #         print(f"Error generating podcast text for episode {ep_num}: {e}")

if __name__ == "__main__":
    main()
