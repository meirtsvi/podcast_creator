import os
import tempfile
from datetime import datetime
from pathlib import Path as p
import re
import glob
import time
from urllib.parse import urlsplit, urlunsplit

import requests
from google import genai
from bs4 import BeautifulSoup
from pypdf import PdfReader

from podcast_creator.config import Configuration, EPISODE_TITLE_FILENAME, EPISODE_DESC_FILENAME, EPISODE_URLS_FILENAME, \
    PROMPT_FOR_SINGLE_URL_PODCAST_EPISODE_DESC_FILENAME, PROMPT_FOR_MULTI_URLS_PODCAST_EPISODE_DESC_FILENAME
from podcast_creator.url_to_md import get_markdown_from_url
from podcast_creator.logger import logger
from podcast_creator.templates import render_template
from podcast_creator.youtube_content_extractor import extract_content_from_youtube

def call_genai_api(prompt, fast_mode=False):
    client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))
    max_retries = 3
    for attempt in range(max_retries):
        try:
            logger.info(f"Calling GenAI API with prompt: {prompt}")
            response = client.models.generate_content(
                #model="gemini-2.0-flash", contents=prompt
               model="gemini-2.5-pro",
               contents=prompt)
            ret = response.text
            break  # Success, exit the loop
        except Exception as e:
            if attempt < max_retries - 1:  # If not the last attempt
                logger.warning(f"Attempt {attempt + 1} failed: {str(e)}. Retrying in 10 seconds...")
                time.sleep(10)  # Wait for 10 seconds before retrying
            else:
                logger.error(f"All {max_retries} attempts failed. Last error: {str(e)}")
                raise  # Re-raise the last exception if all retries failed

    logger.info(f"GenAI API returned: {ret}")
    ret = response.text.strip()
    return ret

def translate_text(text, target_language, fast_mode=False):
    prompt = f"Translate the following text to {target_language}," \
             f"Provide only the translated text without any additional text." \
             f"Don't create empty lines. " \
             f"Keep as a plain text. no newlines.:\n" + text
    translated_text = call_genai_api(prompt, fast_mode)
    return translated_text

def create_episode_title(configuration: Configuration, titles: [], episode_number: int):
    prompt = render_template(configuration.template_for_episode_title, titles=titles)
    title = "פרק " + str(episode_number) + " - " + call_genai_api(prompt)
    final_title = translate_text(title, configuration.output_language)
    return final_title

def create_episode_description(configuration: Configuration, urls: [], titles: [], episode_content_link=None):
    context = {
        "language": configuration.output_language,
        "direction": configuration.text_direction,
        "episode_content_link": episode_content_link,
    }
    # The template must match the context keys built here, so it is derived from the URL
    # count rather than taken from the configuration: callers (personal-podcast) may have
    # configured single-URL prompts while passing several URLs, and vice versa.
    if len(urls) == 1:
        context.update(title=titles[0], link=urls[0])
        template = PROMPT_FOR_SINGLE_URL_PODCAST_EPISODE_DESC_FILENAME
    else:
        context.update(titles=', '.join(titles), links=', '.join(urls))
        template = PROMPT_FOR_MULTI_URLS_PODCAST_EPISODE_DESC_FILENAME

    prompt = render_template(template, **context)

    desc = call_genai_api(prompt)
    final_desc = desc.replace("```html", "").replace("```", "").replace("\n", "")
    return final_desc


# Marks where the chapter list starts, so re-running an episode replaces the previous block
# instead of appending a second one. Renders as nothing.
CHAPTERS_MARKER = "<!--chapters-->"


def format_timestamp(ms: int) -> str:
    seconds = max(int(ms), 0) // 1000
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def add_chapter_timestamps_to_description(configuration: Configuration, timings: list) -> str:
    """Append a `(HH:MM:SS) - Title` line per chapter to the episode description.

    The description is written before the audio exists, so the timings are only known here.
    This is the delivery route that does not depend on the host forwarding the MP3's ID3
    chapter frames: Apple, Spotify and YouTube all read timestamps straight out of the
    description. Each line ends with both a `<br>` and a real newline because the description
    travels as HTML but is parsed for chapters as text.

    Also rewrites episode_desc.txt, which create_episode_folder() wrote without the chapters.
    """
    if not timings:
        return configuration.episode_description

    body = (configuration.episode_description or "").split(CHAPTERS_MARKER)[0]
    lines = "".join(f"({format_timestamp(start_ms)}) - {title}<br>\n"
                    for title, start_ms, _, _ in timings)
    configuration.episode_description = f"{body}{CHAPTERS_MARKER}<br>\n{lines}"

    try:
        desc_file = p(configuration.episode_folder) / EPISODE_DESC_FILENAME
        with open(desc_file, 'w', encoding="utf-8") as f:
            f.write(configuration.episode_description)
    except Exception as e:
        # Bookkeeping only - never let this block the upload.
        logger.error(f"Failed to rewrite {EPISODE_DESC_FILENAME} with chapter timestamps: {e}")

    logger.info(f"Added {len(timings)} chapter timestamps to the episode description")
    return configuration.episode_description


def create_source_list(source_type, batch_size=10) -> list:
    root_directory = p(__file__).parent
    file_name = root_directory / "sources" / f"{source_type}_links.csv"
    if not file_name.exists():
        raise ValueError(
            f"{source_type}_links.csv doesn't exist or is in the wrong location."
        )

    with open(str(file_name), mode="r", encoding="utf-8", newline="") as contents:
        # Read URLs in batches
        urls = []
        batch = []
        for line in contents:
            link = line.strip()
            if link.endswith("/"):
                link = link[:-1]
            if link:
                batch.append(link)
                if len(batch) >= batch_size:
                    urls.append(batch)
                    batch = []

        # Add remaining URLs if any
        if batch:
            urls.append(batch)

        if not urls:
            raise ValueError(f"Error: {source_type}_links.csv does not contain any records.")

        logger.info(f"Found {len(urls)} batches of URLs to process.\n")
        return urls

TRACKING_QUERY_PARAMS = {"fbclid", "gclid", "si"}


def normalize_url(url: str) -> str:
    """Strip tracking query params, the #fragment and a trailing slash so share-sheet variants of a URL compare equal."""
    parts = urlsplit(url.strip())
    query = [param for param in parts.query.split('&') if param
             and not param.lower().startswith("utm_")
             and param.split('=', 1)[0].lower() not in TRACKING_QUERY_PARAMS]
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip('/'), '&'.join(query), ""))


def get_processed_urls(configuration: Configuration) -> set:
    """Read all URLs from episode folders' urls.txt files."""
    processed_urls = set()

    # Find all urls.txt files in episode folders
    url_files = glob.glob(str(p(configuration.podcast_root_folder) / "Episode_*" / EPISODE_URLS_FILENAME))
    for url_file in url_files:
        try:
            with open(url_file, 'r') as f:
                urls = [normalize_url(line) for line in f if line.strip()]
                processed_urls.update(urls)
        except Exception as e:
            logger.error(f"Error reading {url_file}: {str(e)}")

    logger.info(f"Found {len(processed_urls)} processed {configuration.output_language} URLs")
    return processed_urls

def get_next_episode_number(configuration: Configuration) -> int:
    """Get the next episode number based on existing episode folders."""
    podcast_dir = p(configuration.podcast_root_folder)
    episode_folders = glob.glob(str(podcast_dir / "Episode_*"))
    if not episode_folders:
        return 1

    # Extract numbers from folder names and find the highest
    episode_numbers = []
    for folder in episode_folders:
        try:
            num = int(folder.split("Episode_")[-1])
            episode_numbers.append(num)
        except ValueError:
            continue

    return max(episode_numbers) + 1 if episode_numbers else 1

def create_episode_folder(configuration: Configuration):
    # Create episode directory if it doesn't exist
    configuration.episode_folder.mkdir(exist_ok=True)

    previous_summaries_file_path = create_previous_episodes_summaries(configuration)

    episode_dir = p(configuration.episode_folder)
    # Write podcast episode name to a file
    title_filename = episode_dir / EPISODE_TITLE_FILENAME
    with open(title_filename, 'w', encoding="utf-8") as f:
        f.write(configuration.episode_title)

    # Write podcast episode description a file
    desc_file = episode_dir / EPISODE_DESC_FILENAME
    with open(desc_file, 'w', encoding="utf-8") as f:
        f.write(configuration.episode_description)

    logger.info(f"Created episode folder {episode_dir} with {len(configuration.episode_urls)} URLs")
    return previous_summaries_file_path

def extract_text_from_pdf(pdf_path):
    """Extract text from a PDF file using PyPDF."""
    try:
        reader = PdfReader(pdf_path)

        # Extract text from all pages
        text = ""
        for page in reader.pages:
            text += page.extract_text() + "\n"

        return text.strip()

    except Exception as e:
        logger.error(f"Error extracting text from PDF {pdf_path}: {str(e)}")
        return ""


def generate_title_from_text(text):
    prompt = f"Generate a concise, informative title for the article text below. Don't print 'here is concise...', just give the title: {text[:500]}"
    ret = call_genai_api(prompt)
    return ret

def generate_title_from_url(url):
    try:
        md, response = get_markdown_from_url(url)
        final_url = response.url
        logger.info(f"Original URL: {url}")
        logger.info(f"Final URL after redirects: {final_url}")
        if "github.com" in final_url:
            logger.info(f"Skipping {url} because it's a GitHub page")
            return False, "", ""
        if "youtube.com" in final_url or "youtu.be" in final_url:
            title, _, _ = extract_content_from_youtube(final_url)
            return True, title, final_url
        if "dl.dropbox.com" in url:
            title = generate_title_from_text(md)
            return True, title, final_url
        soup = BeautifulSoup(response.text, 'html.parser')
        if soup.title and soup.title.string:
            title = soup.title.string.strip()
            if " - by " in title:
                title = title.split(" - by ")[0].strip()
            soup.title.string = title
            return True, soup.title.string.strip(), final_url
        if md:
            lines = md.splitlines()
            # Check if any of the first 3 lines starts with "# "
            for i in range(min(3, len(lines))):
                line = lines[i].strip()
                if line.startswith("# "):
                    return True, line[2:], final_url
    except Exception as e:
        logger.error(f"Error extracting title from {url}: {str(e)}")
        return False, "", ""
    prompt = f"Generate a concise, informative title for this article URL. Don't print 'here is concise...', just give the title: {final_url if 'final_url' in locals() else url}"
    return True, call_genai_api(prompt), url

def create_previous_episodes_summaries(configuration: Configuration):

    def read_file_with_fallback(path):
        encodings = ['utf-8', 'cp1255', 'iso-8859-1']
        for enc in encodings:
            try:
                with open(path, "r", encoding=enc) as f:
                    return f.read().strip()
            except UnicodeDecodeError:
                continue
        # If all encodings fail, read as binary and replace errors
        with open(path, "rb") as f:
            return f.read().decode('utf-8', errors='replace').strip()

    root_folder = p(configuration.podcast_root_folder)
    output_file = os.path.join(configuration.episode_folder, "summaries.txt")

    with open(output_file, "w", encoding="utf-8") as out_f:
        for subfolder in os.listdir(root_folder):
            match = re.match(r"Episode_(\d+)", subfolder)
            if match:
                episode_number = match.group(1)
                episode_desc_path = os.path.join(root_folder, subfolder, "episode_desc.txt")
                if os.path.isfile(episode_desc_path):
                    desc_content = read_file_with_fallback(episode_desc_path)
                    out_f.write(f"Episode {episode_number} summary:\n{desc_content}\n-------\n")

    logger.info(f"Created previous episodes summaries file: {output_file}")
    return output_file

def get_episodes_with_missing_audio(configuration: Configuration) -> list:
    """Get a list of episodes that have no audio files."""
    missing_audio_episodes = []
    podcast_dir = p(configuration.podcast_root_folder)
    episode_folders = glob.glob(str(podcast_dir / "Episode_*"))
    for folder in episode_folders:
        episode_number = folder.split("Episode_")[-1]
        configuration.set_episode_details(episode_number, "", "")
        audio_file_path = p(folder) / configuration.episode_audio_filename
        if not audio_file_path.exists():
            missing_audio_episodes.append((episode_number, p(folder)))

    return missing_audio_episodes

def extract_content_from_arxiv(url):
    with requests.Session() as session:
        response = session.get(url,
                               verify=False,
                               allow_redirects=True,
                               timeout=30)
        response.raise_for_status()
        soup = BeautifulSoup(response.text, 'html.parser')
        pdf_link = soup.find("a", string=lambda s: s and "view pdf" in s.lower())["href"]
        if not pdf_link:
            logger.error(f"Failed to extract link from arxiv page {url}")
            return None

        file_url = requests.compat.urljoin(url, pdf_link)
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            r = requests.get(file_url)
            tmp.write(r.content)
            tmp.close()

            content = extract_text_from_pdf(tmp.name)
            os.remove(tmp.name)
            return content

if __name__ == "__main__":
    conf_for_episode_desc = Configuration("hebrew")
    conf_for_episode_desc.set_prompts(is_single_url=False)
#    links = ["https://www.calcalist.co.il/calcalistech/article/byptkek111e#google_vignette"]
#    titles = ["Israeli cybersecurity startup Cyera has raised $300 million, reaching a valuation of $1.4 billion."]
    links = ["https://www.calcalist.co.il/calcalistech/article/rjhhkazbwg", "https://www.calcalist.co.il/calcalistech/article/bkvzumfbwe", "https://www.calcalist.co.il/calcalistech/article/bj8wsfmbze", "https://www.calcalist.co.il/calcalistech/article/rytkcg7zbl",
"https://www.calcalist.co.il/calcalistech/article/rkg11rzxb11l", "https://www.calcalist.co.il/calcalistech/article/rjefbqmb11l", "https://www.calcalist.co.il/calcalistech/article/sjdcrmmbbg", "https://www.calcalist.co.il/calcalistech/article/ryneqxvzwe" ]

    titles = ["Intel Israel to Lay Off Hundreds of Employees",
"Intel Acquires Israeli Startup Granulate for $650 Million",
"AI21 Labs Raises $232M from Nvidia and Google at $1.4B Valuation",
"Israeli Tech Veterans Launch New Tel Aviv Accelerator, Omnion",
"Intel to Acquire Israeli Cloud Optimization Startup Granulate for $650 Million",
"Microsoft to Split Teams from Office Suite Globally to Avoid EU Antitrust Fine",
"Pitango Launches 'The Matter' Accelerator for Advanced Materials Startups",
"Xyte Raises $30 Million Series A Led by Intel Capital for its Hardware-as-a-Service Platform"
]

    episode_desc = create_episode_description(conf_for_episode_desc, links, titles, episode_content_link="https://www.dropbox.com/scl/fi/we2pvsuklbxzbmgcflxtj/original_content.txt?rlkey=t82mpmsshy9hek5pssihqbu2p&dl=0")
    print(episode_desc)

    #title = generate_title_from_url("https://dl.dropbox.com/scl/fi/6boeio53wmrqzvhun3lov/content_to_share-1.txt?rlkey=zqd71u8zy4vhi0kh2v11xftvn&dl=1")
    #print(title)