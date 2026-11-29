import asyncio
import edge_tts
import os
import shutil
import uuid
import threading
import subprocess
from tkinter import Tk, filedialog

# A curated list of commonly-used English edge-tts voices, for GUI pickers.
# The full list can be retrieved at runtime with `edge_tts.list_voices()`.
AVAILABLE_VOICES = [
    'en-US-ChristopherNeural',
    'en-US-EricNeural',
    'en-US-GuyNeural',
    'en-US-JennyNeural',
    'en-US-AriaNeural',
    'en-US-MichelleNeural',
    'en-GB-RyanNeural',
    'en-GB-SoniaNeural',
    'en-AU-WilliamNeural',
    'en-AU-NatashaNeural',
    'en-IE-ConnorNeural',
    'en-PH-JamesNeural',
]
DEFAULT_VOICE = AVAILABLE_VOICES[0]
MAX_RETRIES = 5
RETRY_DELAY = 2
# Characters per narration request. Long chapters use big pieces (each request
# has connection overhead: 5000-char pieces narrated a 33 KB chapter in 111s vs
# 164s with 2500); short chapters are split smaller so at least TTS_CONCURRENCY
# pieces run in parallel. Joins are seamless either way.
CHARACTER_LIMIT = 5000
MIN_PIECE_CHARACTERS = 1200


def _piece_limit(text):
    return max(MIN_PIECE_CHARACTERS, min(CHARACTER_LIMIT, -(-len(text) // TTS_CONCURRENCY)))
CONCURRENT_LIMIT = 5  # Number of parallel downloads


def _run_hidden(*args, **kwargs):
    """subprocess.run without flashing a console window for each ffmpeg/ffprobe
    call when running windowless (the packaged .exe, or pythonw for scheduled runs)."""
    if os.name == "nt":
        kwargs.setdefault("creationflags", subprocess.CREATE_NO_WINDOW)
    return subprocess.run(*args, **kwargs)


# Common Windows install locations for FFmpeg that installers/package managers
# sometimes forget (or fail) to add to PATH.
_COMMON_FFMPEG_DIRS = [
    r"C:\ffmpeg\bin",
    r"C:\Program Files\ffmpeg\bin",
    r"C:\Program Files (x86)\ffmpeg\bin",
    os.path.expandvars(r"%USERPROFILE%\scoop\apps\ffmpeg\current\bin"),
    os.path.expandvars(r"%USERPROFILE%\scoop\shims"),
    os.path.expandvars(r"%ChocolateyInstall%\bin"),
    r"C:\ProgramData\chocolatey\bin",
    os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Links"),
]


def _winget_ffmpeg_dirs():
    """winget installs FFmpeg into a version-numbered folder (e.g.
    ...\\Packages\\Gyan.FFmpeg_...\\ffmpeg-9.0.2-full_build\\bin) that changes on
    every upgrade - which also leaves stale PATH entries behind - so search for
    it instead of relying on a fixed path. Newest-looking install first."""
    import glob
    roots = [os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages"),
             r"C:\Program Files\WinGet\Packages"]
    found = []
    for root in roots:
        if os.path.isdir(root):
            found += glob.glob(os.path.join(root, "*FFmpeg*", "*", "bin"))
            found += glob.glob(os.path.join(root, "*FFmpeg*", "bin"))
    found = [d for d in found if os.path.exists(os.path.join(d, "ffmpeg.exe"))]
    return sorted(set(found), key=os.path.getmtime, reverse=True)


def _candidate_dirs():
    return _COMMON_FFMPEG_DIRS + (_winget_ffmpeg_dirs() if os.name == "nt" else [])

# Explicit override directory, e.g. set via the GUI's "FFmpeg folder" field or
# the CLI's --ffmpeg-dir flag, for when ffmpeg/ffprobe aren't on PATH at all.
_ffmpeg_dir_override = os.environ.get("FFMPEG_DIR") or os.environ.get("FFMPEG_PATH") or None


def set_ffmpeg_dir(directory):
    """Point directly at the folder containing ffmpeg(.exe)/ffprobe(.exe),
    bypassing PATH entirely. Pass None (or "") to clear the override."""
    global _ffmpeg_dir_override
    _ffmpeg_dir_override = directory or None


def _find_executable(name):
    """Resolve an executable's full path, trying (in order): an explicit
    override directory, the system PATH, then a handful of common Windows
    install locations that are easy to forget to add to PATH. Returns None if
    it can't be found anywhere."""
    exe_name = name + ".exe" if os.name == "nt" else name

    if _ffmpeg_dir_override:
        candidate = os.path.join(_ffmpeg_dir_override, exe_name)
        if os.path.exists(candidate):
            return candidate

    found = shutil.which(name)
    if found:
        return found

    for directory in _candidate_dirs():
        candidate = os.path.join(directory, exe_name)
        if os.path.exists(candidate):
            return candidate

    return None


def find_ffmpeg_dir():
    """The folder holding a working ffmpeg + ffprobe pair, or None - used by the
    GUI to fill in the 'FFmpeg folder' field automatically."""
    exe = ".exe" if os.name == "nt" else ""
    dirs = ([_ffmpeg_dir_override] if _ffmpeg_dir_override else []) + \
           [os.path.dirname(p) for p in (shutil.which("ffmpeg"),) if p] + _candidate_dirs()
    for directory in dirs:
        if all(os.path.exists(os.path.join(directory, tool + exe)) for tool in ("ffmpeg", "ffprobe")):
            return directory
    return None


def get_ffmpeg_path():
    return _find_executable("ffmpeg") or "ffmpeg"


def get_ffprobe_path():
    return _find_executable("ffprobe") or "ffprobe"


def check_ffmpeg_availability():
    """Returns True if both ffmpeg and ffprobe can be located and actually run
    (via PATH, an explicit override, or a common install location)."""
    ffmpeg_path = _find_executable("ffmpeg")
    ffprobe_path = _find_executable("ffprobe")
    if not ffmpeg_path or not ffprobe_path:
        return False
    for exe in (ffmpeg_path, ffprobe_path):
        try:
            _run_hidden([exe, "-version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            return False
    return True

# Function to split text into chunks within character limit
# Preserves newlines/paragraphs for better audio pacing
def split_text(text, limit):
    lines = text.splitlines()
    chunks = []
    current_chunk = []
    current_size = 0

    for line in lines:
        line_len = len(line)
        if current_size + line_len + 1 > limit:
            if line_len > limit:
                if current_chunk:
                    chunks.append("\n".join(current_chunk))
                    current_chunk = []
                    current_size = 0
                words = line.split()
                temp_line = []
                temp_size = 0
                for word in words:
                    if temp_size + len(word) + 1 > limit:
                        chunks.append(" ".join(temp_line))
                        temp_line = [word]
                        temp_size = len(word) + 1
                    else:
                        temp_line.append(word)
                        temp_size += len(word) + 1
                if temp_line:
                    current_chunk = [" ".join(temp_line)]
                    current_size = len(current_chunk[0])
            else:
                chunks.append("\n".join(current_chunk))
                current_chunk = [line]
                current_size = line_len
        else:
            current_chunk.append(line)
            current_size += line_len + 1

    if current_chunk:
        chunks.append("\n".join(current_chunk))
    return chunks

# Convert text chunk to speech
# A connection to Microsoft can go silent and never finish (edge-tts's own
# receive timeout didn't catch it: two pieces hung for 20+ minutes and stalled
# a whole book). If no audio arrives for this long, the piece is abandoned and
# retried. It's measured between pieces of audio, not over the whole piece, so
# a slow piece that's still sending (some take ~90s) isn't cut off.
STALL_TIMEOUT = 60


async def amain(text: str, file_name: str, voice: str, rate: str, pitch: str) -> None:
    communicate = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch)
    stream = communicate.stream()
    try:
        with open(file_name, "wb") as f:
            while True:
                try:
                    chunk = await asyncio.wait_for(stream.__anext__(), timeout=STALL_TIMEOUT)
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError:
                    raise TimeoutError(f"Microsoft's speech service stopped sending audio "
                                       f"(nothing for {STALL_TIMEOUT}s)")
                if chunk.get("type") == "audio":
                    f.write(chunk["data"])
    finally:
        try:
            await stream.aclose()
        except Exception:
            pass

# Retry logic for each chunk conversion
TTS_CONCURRENCY = 3  # chunks narrated in parallel per chapter (more risks Microsoft rate limits)

# Why the most recent conversion failed, in plain words - the GUI build has no
# console, so callers log this instead of pointing at print() output.
_error_state = threading.local()


def _set_error(message):
    _error_state.message = message


def __getattr__(name):
    # `secondary.last_error` reads the calling thread's own value, so two
    # chapters narrated in parallel never report each other's failures.
    if name == "last_error":
        return getattr(_error_state, "message", None)
    raise AttributeError(name)


def _explain_tts_error(error):
    text = str(error)
    if "403" in text:
        return ("Microsoft's text-to-speech service refused the request (HTTP 403). This usually means "
                "edge-tts is out of date - run 'pip install -U edge-tts' (and rebuild the .exe), "
                "or check that your PC's clock is correct.")
    if "429" in text:
        return "Microsoft's text-to-speech service is rate-limiting requests (HTTP 429). Try again later."
    if "NoAudioReceived" in type(error).__name__ or "No audio" in text:
        return f"No audio was returned - the voice name may be invalid ({text})."
    return f"{type(error).__name__}: {text}"


async def run_with_retries(text: str, file_name: str, semaphore: asyncio.Semaphore, voice: str, rate: str, pitch: str):
    async with semaphore:
        for attempt in range(MAX_RETRIES):
            try:
                await amain(text, file_name, voice, rate, pitch)
                if not os.path.exists(file_name) or os.path.getsize(file_name) == 0:
                    raise RuntimeError("No audio data was saved")
                print(f"Chunk saved: {file_name}")
                return True
            except Exception as e:
                _set_error(_explain_tts_error(e))
                print(f"Attempt {attempt + 1} failed for {file_name}: {e}")
                if "403" in str(e) and attempt >= 1:
                    return False  # an outdated client won't start working on retry 5
                if attempt < MAX_RETRIES - 1:
                    await asyncio.sleep(RETRY_DELAY * (attempt + 1))
                else:
                    print(f"Max retries reached for {file_name}.")
                    return False

def _concat_list_line(path):
    """One line of an FFmpeg concat-demuxer list. Paths are single-quoted, so a
    ' in the path (e.g. a "Storm's Apprentice" folder) must be written as '\\''
    - otherwise FFmpeg cuts the path off at the apostrophe and fails."""
    safe_path = os.path.abspath(path).replace("\\", "/").replace("'", "'\\''")
    return f"file '{safe_path}'\n"


def _ffmpeg_error_summary(stderr_bytes):
    """The last meaningful line of FFmpeg's stderr (the banner comes first)."""
    lines = [l.strip() for l in (stderr_bytes or b"").decode("utf-8", "replace").splitlines() if l.strip()]
    return lines[-1] if lines else "unknown FFmpeg error"


def concatenate_audio(files, output_file):
    print(f"Combining {len(files)} audio files into {output_file}...")

    # Create a temporary file list for ffmpeg, next to the output file
    list_dir = os.path.dirname(output_file) or "."
    list_file_name = os.path.join(list_dir, f"list_{uuid.uuid4().hex[:8]}.txt")
    try:
        # newline="\n": on Windows text mode would write \r\n, and FFmpeg keeps the \r
        with open(list_file_name, 'w', encoding='utf-8', newline="\n") as f:
            for fname in files:
                f.write(_concat_list_line(fname))

        # Run FFmpeg command
        # ffmpeg -f concat -safe 0 -i list.txt -c copy output.mp3
        cmd = [
            get_ffmpeg_path(),
            "-f", "concat",
            "-safe", "0",
            "-i", list_file_name,
            "-c", "copy",
            output_file,
            "-y" # Overwrite output if exists
        ]

        # Suppress output unless error
        _run_hidden(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

        print(f"Successfully created {output_file}")
        return True

    except subprocess.CalledProcessError as e:
        print(f"FFmpeg Error: {e.stderr.decode('utf-8', 'replace')}")
        _set_error(f"FFmpeg failed to join the audio chunks: {_ffmpeg_error_summary(e.stderr)}")
        return False
    except Exception as e:
        print(f"CRITICAL ERROR: Failed to save final file {output_file}: {e}")
        _set_error(f"Failed to save {os.path.basename(output_file)}: {e}")
        return False
    finally:
        # Cleanup the list file
        if os.path.exists(list_file_name):
            os.remove(list_file_name)


def _probe_duration_ms(file_path):
    """Return the duration of a media file in milliseconds using ffprobe."""
    result = _run_hidden(
        [
            get_ffprobe_path(), "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            file_path,
        ],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    try:
        return int(float(result.stdout.strip()) * 1000)
    except ValueError:
        return 0


def _ffmetadata_escape(value):
    # Backslash first, or it would double-escape the escapes added after it.
    return (str(value).replace("\\", "\\\\").replace("=", "\\=").replace(";", "\\;")
            .replace("#", "\\#").replace("\n", "\\\n"))


def _prepare_cover(cover_path, work_dir):
    """A JPEG/PNG copy of the cover that FFmpeg can embed (RoyalRoad sometimes
    serves WebP etc.). Returns (path, is_temporary) or (None, False)."""
    if not cover_path or not os.path.exists(cover_path):
        return None, False
    if os.path.splitext(cover_path)[1].lower() in (".jpg", ".jpeg", ".png"):
        return cover_path, False
    try:
        from PIL import Image
        converted = os.path.join(work_dir, f"cover_{uuid.uuid4().hex[:8]}.jpg")
        Image.open(cover_path).convert("RGB").save(converted, "JPEG", quality=92)
        return converted, True
    except Exception as e:
        print(f"Could not convert cover for the audiobook: {e}")
        return None, False


# Edge's narration MP3s are 24 kHz mono at 48 kbps, so 64 kbps AAC keeps all of
# their quality. The "fast" AAC coder is ~9x quicker than FFmpeg's default
# (6s vs 54s for a 32-minute chapter) with no audible difference for speech.
AUDIOBOOK_BITRATE = "64k"
AAC_ENCODE_ARGS = ["-c:a", "aac", "-aac_coder", "fast", "-b:a", AUDIOBOOK_BITRATE]


def encode_chapter_aac(source_path, output_path):
    """Encode one chapter's MP3 to AAC (.m4a) - the audiobook's own format - so
    the .m4b can later be assembled by copying instead of re-encoding the
    whole book. Writes to a temp file first. Returns True on success."""
    temp = f"{output_path}.{uuid.uuid4().hex[:6]}.tmp.m4a"
    try:
        _run_hidden([get_ffmpeg_path(), "-i", source_path, "-vn", *AAC_ENCODE_ARGS,
                     "-f", "mp4", temp, "-y"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        os.replace(temp, output_path)
        return True
    except subprocess.CalledProcessError as e:
        _set_error(f"FFmpeg couldn't convert {os.path.basename(source_path)}: {_ffmpeg_error_summary(e.stderr)}")
        return False
    except OSError as e:
        _set_error(f"Couldn't save {os.path.basename(output_path)}: {e}")
        return False
    finally:
        if os.path.exists(temp):
            try:
                os.remove(temp)
            except OSError:
                pass


def build_audiobook(chapter_files, chapter_titles, output_path, title=None, author=None, cover_path=None,
                    album=None, durations_ms=None, copy_audio=False):
    """Combine one finished audio file per chapter into an M4B audiobook with
    chapter markers, title/author tags and (if given) embedded cover art.
    Writes to a temporary file first, so a failed rebuild never destroys the
    previous audiobook. Leaves the per-chapter source files untouched."""
    if not chapter_files:
        return False

    out_dir = os.path.dirname(output_path) or "."
    token = uuid.uuid4().hex[:8]
    list_file_name = os.path.join(out_dir, f"list_{token}.txt")
    metadata_file_name = os.path.join(out_dir, f"chapters_{token}.txt")
    temp_output = os.path.join(out_dir, f".building_{token}.m4b")
    cover_file, cover_is_temp = _prepare_cover(cover_path, out_dir)

    try:
        with open(list_file_name, "w", encoding="utf-8", newline="\n") as f:
            for fname in chapter_files:
                f.write(_concat_list_line(fname))

        metadata_lines = [";FFMETADATA1"]
        for key, value in (("title", title), ("artist", author), ("album_artist", author),
                           ("album", album or title), ("genre", "Audiobook")):
            if value:
                metadata_lines.append(f"{key}={_ffmetadata_escape(value)}")
        cursor_ms = 0
        for i, (fname, chapter_title) in enumerate(zip(chapter_files, chapter_titles)):
            duration_ms = (durations_ms[i] if durations_ms and i < len(durations_ms) and durations_ms[i]
                           else _probe_duration_ms(fname))
            metadata_lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={cursor_ms}",
                               f"END={cursor_ms + duration_ms}", f"title={_ffmetadata_escape(chapter_title)}"]
            cursor_ms += duration_ms

        # newline="\n": on Windows text mode writes \r\n, and FFmpeg would keep the \r
        # at the end of every tag and chapter title (e.g. "C_Mantis\r").
        with open(metadata_file_name, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(metadata_lines))

        cmd = [get_ffmpeg_path(), "-f", "concat", "-safe", "0", "-i", list_file_name, "-i", metadata_file_name]
        if cover_file:
            cmd += ["-i", cover_file]
        cmd += ["-map", "0:a", "-map_metadata", "1", "-map_chapters", "1"]
        if cover_file:
            cmd += ["-map", "2:v", "-c:v", "copy", "-disposition:v:0", "attached_pic"]
        # copy_audio: inputs are already AAC (see encode_chapter_aac), so just
        # stitch them together - seconds instead of re-encoding the whole book.
        cmd += (["-c:a", "copy"] if copy_audio else AAC_ENCODE_ARGS)
        cmd += ["-movflags", "+faststart", "-f", "mp4", temp_output, "-y"]
        _run_hidden(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        os.replace(temp_output, output_path)
        print(f"Successfully created audiobook {output_path}")
        return True
    except subprocess.CalledProcessError as e:
        print(f"FFmpeg Error building audiobook: {e.stderr.decode('utf-8', 'replace')}")
        _set_error(f"FFmpeg failed to build the audiobook: {_ffmpeg_error_summary(e.stderr)}")
        return False
    except Exception as e:
        print(f"CRITICAL ERROR: Failed to build audiobook {output_path}: {e}")
        _set_error(f"Failed to build the audiobook: {e}")
        return False
    finally:
        for f in (list_file_name, metadata_file_name, temp_output) + ((cover_file,) if cover_is_temp else ()):
            if f and os.path.exists(f):
                try:
                    os.remove(f)
                except OSError:
                    pass


def tag_mp3(path, title=None, album=None, artist=None, track=None, cover_path=None):
    """Embed cover art and tags (title / album / artist / track number) into a
    chapter MP3 so phone players show the book's cover and keep chapters
    grouped and in order. Audio is copied, not re-encoded. Returns True on success."""
    work_dir = os.path.dirname(path) or "."
    cover_file, cover_is_temp = _prepare_cover(cover_path, work_dir)
    temp = f"{path}.{uuid.uuid4().hex[:6]}.tagging.mp3"
    try:
        cmd = [get_ffmpeg_path(), "-i", path]
        if cover_file:
            cmd += ["-i", cover_file]
        cmd += ["-map", "0:a"]  # drops any old embedded picture
        if cover_file:
            cmd += ["-map", "1:v", "-c:v", "copy", "-disposition:v:0", "attached_pic",
                    "-metadata:s:v", "title=Album cover", "-metadata:s:v", "comment=Cover (front)"]
        cmd += ["-c:a", "copy", "-id3v2_version", "3", "-write_id3v1", "1"]
        for key, value in (("title", title), ("album", album), ("artist", artist), ("album_artist", artist),
                           ("track", track), ("genre", "Audiobook")):
            if value:
                cmd += ["-metadata", f"{key}={value}"]
        cmd += ["-f", "mp3", temp, "-y"]
        _run_hidden(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        os.replace(temp, path)
        return True
    except subprocess.CalledProcessError as e:
        _set_error(f"FFmpeg couldn't tag {os.path.basename(path)}: {_ffmpeg_error_summary(e.stderr)}")
        return False
    except OSError as e:
        _set_error(f"Couldn't save {os.path.basename(path)}: {e}")
        return False
    finally:
        for f in (temp,) + ((cover_file,) if cover_is_temp else ()):
            if f and os.path.exists(f):
                try:
                    os.remove(f)
                except OSError:
                    pass


def preview_voice(voice, rate="+0%", pitch="+0Hz", text=None):
    """Narrate a short sample with the given voice settings and return the
    path of a WAV file (playable with winsound), or None on failure (see last_error)."""
    import tempfile
    sample = text or ("Hello! This is how chapters will sound with this voice. "
                      "The storm rolled in over the mountains as the apprentice lit the lantern.")
    work = os.path.join(tempfile.gettempdir(), "RoyalRoadScraper_preview")
    os.makedirs(work, exist_ok=True)
    mp3 = os.path.join(work, "preview.mp3")
    wav = os.path.join(work, "preview.wav")
    try:
        asyncio.run(amain(sample, mp3, voice, rate, pitch))
        _run_hidden([get_ffmpeg_path(), "-i", mp3, wav, "-y"], check=True,
                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        return wav
    except Exception as e:
        _set_error(_explain_tts_error(e) if not isinstance(e, subprocess.CalledProcessError) else
                   f"FFmpeg couldn't convert the preview: {_ffmpeg_error_summary(e.stderr)}")
        return None


async def _list_voices_async():
    return await edge_tts.list_voices()


def list_all_voices(language_prefix=None):
    """Every voice Microsoft's service offers (optionally only one language,
    e.g. 'en-'), as short names sorted by locale. Raises on network errors."""
    voices = asyncio.run(_list_voices_async())
    names = sorted({v["ShortName"] for v in voices
                    if not language_prefix or v["ShortName"].startswith(language_prefix)})
    return names

# Delete temporary chunk files
def cleanup_files(files):
    print("Cleaning up temporary chunk files...")
    for file in files:
        try:
            if os.path.exists(file):
                 os.remove(file)
        except Exception as e:
            print(f"Error restoring file {file}: {e}")

# Sanitize filename
def safe_filename(name):
    return "".join([c for c in name if c.isalpha() or c.isdigit() or c in (' ', '-', '_')]).rstrip()

STOPPED_REASON = "stopped by user"


async def process_single_file(file_path, semaphore, voice=DEFAULT_VOICE, rate="+0%", pitch="+0Hz", stop_event=None):
    print(f"Processing: {file_path}")
    with open(file_path, "r", encoding="utf-8") as file:
        user_text = file.read()

    if not user_text.strip():
        print(f"Skipping empty file: {file_path}")
        return None

    chunks = split_text(user_text, _piece_limit(user_text))

    target_dir = os.path.dirname(os.path.abspath(file_path))
    raw_base_name = os.path.splitext(os.path.basename(file_path))[0]
    base_name = safe_filename(raw_base_name)
    output_filename = os.path.join(target_dir, f"{base_name}.mp3")

    # Chunks left by an earlier attempt (e.g. narration worked but joining
    # failed). Reuse them if they form exactly one complete set for this text;
    # otherwise they're partial/mixed leftovers, so delete them and start over.
    import glob
    import re
    orphan_pattern = os.path.join(glob.escape(target_dir), f"{glob.escape(base_name)}_????????_chunk_*.mp3")
    leftovers = glob.glob(orphan_pattern)
    if leftovers:
        by_number = {}
        for path in leftovers:
            match = re.search(r"_chunk_(\d+)\.mp3$", path)
            if match and os.path.getsize(path) > 0:
                by_number.setdefault(int(match.group(1)), []).append(path)
        # A complete set made with the current piece size, or with the fixed
        # CHARACTER_LIMIT older versions always used (short chapters are now
        # split differently, but their old chunks are just as good).
        possible_counts = {len(chunks), len(split_text(user_text, CHARACTER_LIMIT))}
        piece_count = len(by_number)
        complete = (piece_count in possible_counts
                    and sorted(by_number) == list(range(1, piece_count + 1))
                    and all(len(paths) == 1 for paths in by_number.values()))
        if complete:
            print(f"Reusing {piece_count} audio chunks from an earlier attempt for {base_name}.")
            ordered_files = [by_number[i][0] for i in range(1, piece_count + 1)]
            try:
                reused = concatenate_audio(ordered_files, output_filename)
            except Exception as e:
                print(f"Reusing earlier chunks failed: {e}")
                reused = False
            if reused:
                cleanup_files(ordered_files)
                return output_filename
            # Joining failed even with good chunks - fall through and regenerate.
        cleanup_files(glob.glob(orphan_pattern))

    tasks = []
    chunk_files_map = {}

    for idx, chunk in enumerate(chunks):
        unique_id = uuid.uuid4().hex[:8]
        file_name = os.path.join(target_dir, f"{base_name}_{unique_id}_chunk_{idx+1}.mp3")
        chunk_files_map[idx] = file_name
        tasks.append(run_with_retries(chunk, file_name, semaphore, voice, rate, pitch))

    narration = asyncio.gather(*tasks)
    # Stop cancels narration mid-chapter instead of waiting minutes for it to finish.
    while stop_event is not None and not narration.done():
        if stop_event.is_set():
            narration.cancel()
            try:
                await narration
            except asyncio.CancelledError:
                pass
            cleanup_files(list(chunk_files_map.values()))  # a partial set is useless
            _set_error(STOPPED_REASON)
            return None
        await asyncio.wait({narration}, timeout=0.25)
    results = await narration

    if not all(results):
        print(f"Error: Some chunks failed to download for {base_name}. Aborting concatenation.")
        # Chunk names are random per attempt, so leftovers would never be reused - remove them.
        cleanup_files(list(chunk_files_map.values()))
        return None

    ordered_files = [chunk_files_map[i] for i in range(len(chunks))]

    success = False
    try:
        success = concatenate_audio(ordered_files, output_filename)  # sets last_error on failure
    except Exception as e:
        _set_error(f"Unexpected error joining audio chunks: {e}")
        print(f"Unexpected error during concatenation wrapper: {e}")
    finally:
        # Chunks are regenerated on the next attempt anyway, so never leave them behind.
        cleanup_files(ordered_files)

    return output_filename if success else None

async def process_all_files(file_paths):
    semaphore = asyncio.Semaphore(CONCURRENT_LIMIT)
    for file_path in file_paths:
        await process_single_file(file_path, semaphore)

if __name__ == "__main__":
    root = Tk()
    root.withdraw()

    file_paths = filedialog.askopenfilenames(
        title="Select one or more text files",
        filetypes=[("Text files", "*.txt"), ("All files", "*.*")]
    )

    root.destroy()

    if file_paths:
        asyncio.run(process_all_files(file_paths))
    else:
        print("No files selected.")


def convert_text_file_to_audio(file_path, voice=DEFAULT_VOICE, rate="+0%", pitch="+0Hz", stop_event=None):
    """
    Wrapper function to convert a single text file to audio.
    This handles the asyncio loop and semaphore creation internally.
    Returns the path to the generated MP3, or None on failure (or when
    `stop_event` is set mid-way; last_error is then STOPPED_REASON).
    """
    _set_error(None)
    semaphore = asyncio.Semaphore(TTS_CONCURRENCY)
    return asyncio.run(process_single_file(file_path, semaphore, voice, rate, pitch, stop_event=stop_event))
