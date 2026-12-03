import io
import os
import re
import time
import asyncio
import logging
import hashlib
import urllib.request

from PIL import Image, ImageDraw, ImageFont
from config import BOT_USERNAME, RADIO_IMG, TRANSCODE_HWACCEL
from driver.filters import command, other_filters
from driver.queues import QUEUE, add_to_queue, clear_queue, get_queue, set_live, set_active_thread
from driver.clients import call_py
from driver.decorators import authorized_users_only, errors, errors_cb
from driver.utils import (
    control_panel,
    ensure_assistant_in_chat,
    drop_stale_queue,
    can_manage_vc,
    current_position,
)
from pytgcalls.types import MediaStream, AudioQuality, VideoQuality
from pyrogram import Client, filters
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

log = logging.getLogger(__name__)


async def _probe_duration(path):
    """Duration of a media file in seconds (0.0 if unknown / not probeable)."""
    try:
        p = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "csv=p=0", path,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(p.communicate(), 20)
        return float(out.decode().strip())
    except Exception:
        return 0.0


async def _probe_vcodec(path):
    """Codec name of the first video stream ('' if unknown)."""
    try:
        p = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=codec_name", "-of", "csv=p=0", path,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(p.communicate(), 20)
        return out.decode().strip()
    except Exception:
        return ""


def _render_card(station, art_url=None):
    """Render a static placeholder image (station name + LIVE over the radio art)
    to stream as the voice-chat video feed. Cached per station."""
    key = hashlib.md5((station + (art_url or "")).encode()).hexdigest()[:10]
    out = os.path.join("downloads", f"rcard_{key}.png")
    if os.path.exists(out):
        return out
    W, H = 1280, 720
    # Try to fetch station artwork (GTA stations have logos at gtamusic.fun/logos/{game}/{station}.webp)
    bg = None
    if art_url:
        try:
            log.info(f"Fetching artwork for {station}: {art_url}")
            req = urllib.request.Request(art_url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"})
            data = urllib.request.urlopen(req, timeout=12).read()
            log.info(f"Downloaded {len(data)} bytes for {station}")
            bg = Image.open(io.BytesIO(data)).convert("RGBA")
            log.info(f"Opened image for {station}: {bg.size} {bg.mode}")
            # Resize to cover, maintaining aspect ratio
            bg.thumbnail((W, H), Image.LANCZOS)
            # Create dark backdrop
            backdrop = Image.new("RGB", (W, H), (18, 18, 28))
            # Center the artwork
            x = (W - bg.width) // 2
            y = (H - bg.height) // 2
            backdrop.paste(bg, (x, y), bg if bg.mode == "RGBA" else None)
            bg = backdrop
            log.info(f"Rendered artwork for {station}")
        except Exception as e:
            log.warning(f"Failed to fetch/render artwork for {station}: {e}")
            bg = None
    if bg is None:
        try:
            if str(RADIO_IMG).startswith("http"):
                data = urllib.request.urlopen(RADIO_IMG, timeout=12).read()
                bg = Image.open(io.BytesIO(data)).convert("RGB")
            else:
                bg = Image.open(RADIO_IMG).convert("RGB")
            bg = bg.resize((W, H))
            bg = Image.blend(bg, Image.new("RGB", (W, H), (0, 0, 0)), 0.5)  # darken for legibility
        except Exception:
            bg = Image.new("RGB", (W, H), (18, 18, 28))
    draw = ImageDraw.Draw(bg)
    try:
        f_big = ImageFont.truetype("driver/source/medium.ttf", 66)
        f_small = ImageFont.truetype("driver/source/regular.ttf", 38)
    except Exception:
        f_big = f_small = ImageFont.load_default()
    name = station if len(station) <= 38 else station[:37] + "…"
    draw.text((64, 300), name, fill=(255, 255, 255), font=f_big)
    draw.text((64, 392), "RADIO  •  LIVE", fill=(255, 90, 90), font=f_small)
    try:
        bg.save(out)
        return out
    except Exception:
        return None

# Active now-playing cards: chat_id -> {"msg", "stream", "name", "last"}
RADIO = {}


def _icy_metadata(url):
    """Best-effort ICY read: station name (header) + current track (StreamTitle
    from the first inline metadata block). Returns {} on any failure."""
    info = {}
    try:
        req = urllib.request.Request(url, headers={"Icy-MetaData": "1", "User-Agent": "Mozilla/5.0"})
        resp = urllib.request.urlopen(req, timeout=12)
    except Exception:
        return info
    try:
        name = resp.headers.get("icy-name")
        if name:
            info["name"] = name.strip()
        metaint = int(resp.headers.get("icy-metaint", "0") or 0)
        if metaint > 0:
            resp.read(metaint)               # skip one audio block
            length = resp.read(1)
            if length:
                meta = resp.read(ord(length) * 16).decode("utf-8", "ignore")
                m = re.search(r"StreamTitle='(.*?)';", meta)
                if m and m.group(1).strip():
                    info["title"] = m.group(1).strip()
    except Exception:
        pass
    finally:
        try:
            resp.close()
        except Exception:
            pass
    return info


def _caption(station, track):
    cap = f"📻 **Now playing radio**\n🎙 {station[:60]}"
    if track:
        cap += f"\n🎶 `{track[:96]}`"
    return cap

# Curated internet-radio presets (same set as tg-mpv-bot). Override with the
# RADIO_STATIONS env var: "Name=url,Name2=url2,...".
DEFAULT_STATIONS = [
    ("Record Techno", "https://radiorecord.hostingradio.ru/techno96.aacp"),
    ("Record Trancemission", "https://radiorecord.hostingradio.ru/tm96.aacp"),
    ("Record Deep", "https://radiorecord.hostingradio.ru/deep96.aacp"),
    ("Hardcore Radio NL — hardcore/gabber", "http://stream.hardcoreradio.nl:8000/;"),
    ("Radio Paradise — eclectic rock", "https://stream.radioparadise.com/mp3-192"),
    ("FIP — eclectic, Radio France", "https://icecast.radiofrance.fr/fip-midfi.mp3"),
    ("Nightride FM — synthwave", "https://stream.nightride.fm/nightride.mp3"),
    ("KEXP Seattle — indie", "https://kexp-mp3-128.streamguys1.com/kexp128.mp3"),
    ("SomaFM Groove Salad — ambient", "https://somafm.com/groovesalad.pls"),
    ("SomaFM Drone Zone — ambient", "https://somafm.com/dronezone.pls"),
    ("SomaFM Indie Pop Rocks! — alternative", "https://somafm.com/indiepop.pls"),
    ("SomaFM Secret Agent — lounge", "https://somafm.com/secretagent.pls"),
    ("SomaFM Deep Space One — ambient", "https://somafm.com/deepspaceone.pls"),
    ("SomaFM Underground 80s — alternative", "https://somafm.com/u80s.pls"),
    ("SomaFM Space Station Soma — electronic", "https://somafm.com/spacestation.pls"),
    ("SomaFM Lush — electronic", "https://somafm.com/lush.pls"),
    ("SomaFM Synphaera Radio — ambient", "https://somafm.com/synphaera.pls"),
    ("SomaFM Left Coast 70s", "https://somafm.com/seventies.pls"),
    ("SomaFM DEF CON Radio — electronic", "https://somafm.com/defcon.pls"),
    ("SomaFM Folk Forward", "https://somafm.com/folkfwd.pls"),
    ("SomaFM Boot Liquor — americana", "https://somafm.com/bootliquor.pls"),
    ("SomaFM Beat Blender — electronic", "https://somafm.com/beatblender.pls"),
    ("SomaFM Bossa Beyond — bossanova", "https://somafm.com/bossa.pls"),
    ("SomaFM ThistleRadio — celtic", "https://somafm.com/thistle.pls"),
    ("SomaFM The Trip — electronic", "https://somafm.com/thetrip.pls"),
    ("SomaFM PopTron — alternative", "https://somafm.com/poptron.pls"),
    ("SomaFM Heavyweight Reggae", "https://somafm.com/reggae.pls"),
    ("SomaFM Sonic Universe — jazz", "https://somafm.com/sonicuniverse.pls"),
    ("SomaFM Illinois Street Lounge", "https://somafm.com/illstreet.pls"),
    ("SomaFM Suburbs of Goa — world", "https://somafm.com/suburbsofgoa.pls"),
    ("SomaFM The Dark Zone — ambient", "https://somafm.com/darkzone.pls"),
    ("SomaFM Vaporwaves — electronic", "https://somafm.com/vaporwaves.pls"),
    ("SomaFM cliqhop idm — electronic", "https://somafm.com/cliqhop.pls"),
    ("SomaFM Dub Step Beyond — electronic", "https://somafm.com/dubstep.pls"),
    ("SomaFM Metal Detector", "https://somafm.com/metal.pls"),
    ("SomaFM Covers — eclectic", "https://somafm.com/covers.pls"),
    ("SomaFM Doomed — ambient", "https://somafm.com/doomed.pls"),
]

# GTA Radio (gtamusic.fun) — full in-game station broadcasts, organized by game.
# These are fixed-length recordings, not endless live streams: playback stops at the
# end. The site simulates "live" by seeking in its JS; here we just start from the top.
# Format: (display_name, stream_url, game_id, station_slug)
# Artwork: https://gtamusic.fun/logos/{game_id}/{station_slug}.webp (HD: /logos-hd/{station_slug}.webp)
GTA_STATIONS = {
    "GTA 1 (1997)": [
        ("N-CT FM", "https://audio.gtamusic.fun/stations/LTnXhpncxuA.m4a", "gta1", "n-ct-fm"),
        ("Radio '76 FM", "https://audio.gtamusic.fun/stations/TE_ElOiPfzQ.m4a", "gta1", "radio-76-fm"),
        ("Head Radio", "https://audio.gtamusic.fun/stations/lUqQperoyUc.m4a", "gta1", "head-radio"),
        ("The Fix FM", "https://audio.gtamusic.fun/stations/zdVEgLqOAY0.m4a", "gta1", "the-fix-fm"),
        ("It's Unleashed FM", "https://audio.gtamusic.fun/stations/BzcGPZT8Co4.m4a", "gta1", "its-unleashed-fm"),
        ("The Fergus Buckner Show FM", "https://audio.gtamusic.fun/stations/J5ze_4lZOHs.m4a", "gta1", "the-fergus-buckner-show-fm"),
        ("Brooklyn Underground FM", "https://audio.gtamusic.fun/stations/KdibDxLGUQA.m4a", "gta1", "brooklyn-underground-fm"),
    ],
    "GTA London (1999)": [
        ("Bush Sounds", "https://audio.gtamusic.fun/stations/bN0p889iNLE.m4a", "london", "bush-sounds"),
        ("Heavy Heavy Monster Sound", "https://audio.gtamusic.fun/stations/OEojCo6ixKA.m4a", "london", "heavy-heavy-monster-sound"),
        ("Blow Upradio", "https://audio.gtamusic.fun/stations/WC2N9FuyK2U.m4a", "london", "blow-upradio"),
        ("Kaleidoscope", "https://audio.gtamusic.fun/stations/MCidPDqHLBc.m4a", "london", "kaleidoscope"),
        ("Sound of Soho", "https://audio.gtamusic.fun/stations/9ZVdR_4UEf8.m4a", "london", "sound-of-soho"),
        ("Radio Penelope", "https://audio.gtamusic.fun/stations/7gEvRgfcbNM.m4a", "london", "radio-penelope"),
        ("Radio Andorra", "https://audio.gtamusic.fun/stations/-K21D_NgW7E.m4a", "london", "radio-andorra"),
        ("Westminster Wireless", "https://audio.gtamusic.fun/stations/uOkDQEkuLkk.m4a", "london", "westminster-wireless"),
        ("Radio 7", "https://audio.gtamusic.fun/stations/kRyYke_hdTE.m4a", "london", "radio-7"),
        ("GTA Pomp", "https://audio.gtamusic.fun/stations/c7NgrKlHm_w.m4a", "london", "gta-pomp"),
        ("GTA Spy Theme", "https://audio.gtamusic.fun/stations/ap2ix7A_NH4.m4a", "london", "gta-spy-theme"),
        ("Austin Allegro Chase", "https://audio.gtamusic.fun/stations/m-cxv2oy5u8.m4a", "london", "austin-allegro-chase"),
    ],
    "GTA 2 (1999)": [
        ("Head Radio", "https://audio.gtamusic.fun/stations/Vm0BawsJZX8.m4a", "gta2", "head-radio"),
        ("Rockstar Radio", "https://audio.gtamusic.fun/stations/KEUlQYWqdIU.m4a", "gta2", "rockstar-radio"),
        ("KREZ", "https://audio.gtamusic.fun/stations/ggPvlJYt024.m4a", "gta2", "krez"),
        ("Lo-Fi FM", "https://audio.gtamusic.fun/stations/-FWKeX-TzbE.m4a", "gta2", "lo-fi-fm"),
        ("Futuro FM", "https://audio.gtamusic.fun/stations/J9rH8t974KE.m4a", "gta2", "futuro-fm"),
        ("Funami FM", "https://audio.gtamusic.fun/stations/kiuQ0OGDPSY.m4a", "gta2", "funami-fm"),
        ("Lithium FM", "https://audio.gtamusic.fun/stations/mnX12FQljqc.m4a", "gta2", "lithium-fm"),
        ("King 130.7", "https://audio.gtamusic.fun/stations/m-69IIauJQA.m4a", "gta2", "king-130-7"),
        ("Osmosis FM", "https://audio.gtamusic.fun/stations/Jjx8ljQvwuY.m4a", "gta2", "osmosis-fm"),
        ("Heavenly Radio", "https://audio.gtamusic.fun/stations/fp6fDqcb4b8.m4a", "gta2", "heavenly-radio"),
        ("KGBH", "https://audio.gtamusic.fun/stations/YnjvZaA6UIY.m4a", "gta2", "kgbh"),
    ],
    "GTA 3 (2001)": [
        ("Head Radio", "https://audio.gtamusic.fun/stations/ZQ-RJgttbxk.m4a", "gta3", "head-radio"),
        ("Double Clef FM", "https://audio.gtamusic.fun/stations/9bw1KjcAogI.m4a", "gta3", "double-clef-fm"),
        ("K-Jah", "https://audio.gtamusic.fun/stations/UaeqnBXhgis.m4a", "gta3", "k-jah"),
        ("Rise FM", "https://audio.gtamusic.fun/stations/oGmy00Ty5CY.m4a", "gta3", "rise-fm"),
        ("Lips 106", "https://audio.gtamusic.fun/stations/wCSpNINlZ6I.m4a", "gta3", "lips-106"),
        ("Game Radio", "https://audio.gtamusic.fun/stations/eeKl3DuHu9o.m4a", "gta3", "game-radio"),
        ("MSX FM", "https://audio.gtamusic.fun/stations/E8CYbJxl0M8.m4a", "gta3", "msx-fm"),
        ("Flashback 95.6", "https://audio.gtamusic.fun/stations/68oEhjYy25g.m4a", "gta3", "flashback-95-6"),
        ("Chatterbox FM", "https://audio.gtamusic.fun/stations/sfd-QYL6BS8.m4a", "gta3", "chatterbox-fm"),
    ],
    "GTA Vice City (2002)": [
        ("Wildstyle", "https://audio.gtamusic.fun/stations/F83ko1SAFDY.m4a", "vc", "wildstyle"),
        ("Flash FM", "https://audio.gtamusic.fun/stations/IH9X6LBrADs.m4a", "vc", "flash-fm"),
        ("K-Chat", "https://audio.gtamusic.fun/stations/uL-Jh05sPSY.m4a", "vc", "k-chat"),
        ("Fever 105", "https://audio.gtamusic.fun/stations/UQ5mXkJqnb4.m4a", "vc", "fever-105"),
        ("V-Rock", "https://audio.gtamusic.fun/stations/51t5o0PQjZg.m4a", "vc", "v-rock"),
        ("VCPR", "https://audio.gtamusic.fun/stations/NqAh-S0nhVk.m4a", "vc", "vcpr"),
        ("Radio Espantoso", "https://audio.gtamusic.fun/stations/qleI4nDxAI8.m4a", "vc", "radio-espantoso"),
        ("Emotion 98.3", "https://audio.gtamusic.fun/stations/9mOExO2BIEQ.m4a", "vc", "emotion-98-3"),
        ("Wave 103", "https://audio.gtamusic.fun/stations/9h9oGETYjuc.m4a", "vc", "wave-103"),
    ],
    "GTA San Andreas (2004)": [
        ("Playback FM", "https://audio.gtamusic.fun/stations/uvkkN2REaXQ.m4a", "sa", "playback-fm"),
        ("K-Rose", "https://audio.gtamusic.fun/stations/89Fk57m1eYs.m4a", "sa", "k-rose"),
        ("K-DST", "https://audio.gtamusic.fun/stations/LAoHCMu4xto.m4a", "sa", "k-dst"),
        ("Bounce FM", "https://audio.gtamusic.fun/stations/KZUfoNjKAPU.m4a", "sa", "bounce-fm"),
        ("SF-UR", "https://audio.gtamusic.fun/stations/SlVicJ9SZt4.m4a", "sa", "sf-ur"),
        ("Radio Los Santos", "https://audio.gtamusic.fun/stations/nQByeQ8f6Fk.m4a", "sa", "radio-los-santos"),
        ("Radio X", "https://audio.gtamusic.fun/stations/LKo2DoOb5nc.m4a", "sa", "radio-x"),
        ("CSR 103.9", "https://audio.gtamusic.fun/stations/ZxBUyIaPOo8.m4a", "sa", "csr-103-9"),
        ("K-Jah West", "https://audio.gtamusic.fun/stations/CCk3ZBv3KkA.m4a", "sa", "k-jah-west"),
        ("Master Sounds 98.3", "https://audio.gtamusic.fun/stations/SSJou5wCuEc.m4a", "sa", "master-sounds-98-3"),
        ("WCTR", "https://audio.gtamusic.fun/stations/bZcgMrHnDfI.m4a", "sa", "wctr"),
    ],
    "GTA Liberty City Stories (2005)": [
        ("Head Radio", "https://audio.gtamusic.fun/stations/3NTf9s6oC_k.m4a", "lcs", "head-radio"),
        ("Double Clef FM", "https://audio.gtamusic.fun/stations/RZfybeNP10M.m4a", "lcs", "double-clef-fm"),
        ("K-Jah", "https://audio.gtamusic.fun/stations/I5sO-AuWGeY.m4a", "lcs", "k-jah"),
        ("Rise FM", "https://audio.gtamusic.fun/stations/nCN6GiJXQE0.m4a", "lcs", "rise-fm"),
        ("Lips 106", "https://audio.gtamusic.fun/stations/5WOoh-q7gXM.m4a", "lcs", "lips-106"),
        ("Radio Del Mundo", "https://audio.gtamusic.fun/stations/HNyOgRt9Dqw.m4a", "lcs", "radio-del-mundo"),
        ("MSX 98", "https://audio.gtamusic.fun/stations/9D-Pt9gR4FE.m4a", "lcs", "msx-98"),
        ("Flashback FM", "https://audio.gtamusic.fun/stations/NYVOGtXtims.m4a", "lcs", "flashback-fm"),
        ("The Liberty Jam", "https://audio.gtamusic.fun/stations/XGm7nZ2HMKE.m4a", "lcs", "the-liberty-jam"),
        ("LCFR", "https://audio.gtamusic.fun/stations/fiei3AvegZo.m4a", "lcs", "lcfr"),
    ],
    "GTA Vice City Stories (2006)": [
        ("Flash FM", "https://audio.gtamusic.fun/stations/-uKkxGb3OcM.m4a", "vcs", "flash-fm"),
        ("V-Rock", "https://audio.gtamusic.fun/stations/L0ejZEUwSeg.m4a", "vcs", "v-rock"),
        ("Paradise FM", "https://audio.gtamusic.fun/stations/Ti360Mx_0aE.m4a", "vcs", "paradise-fm"),
        ("VCFL", "https://audio.gtamusic.fun/stations/gQlsIr8wTN0.m4a", "vcs", "vcfl"),
        ("Radio Espantoso", "https://audio.gtamusic.fun/stations/Y2ZxIkZANks.m4a", "vcs", "radio-espantoso"),
        ("Emotion 98.3", "https://audio.gtamusic.fun/stations/on8PwFZCep0.m4a", "vcs", "emotion-98-3"),
        ("Wave 103", "https://audio.gtamusic.fun/stations/NDnVROj95lM.m4a", "vcs", "wave-103"),
        ("Fresh 105 FM", "https://audio.gtamusic.fun/stations/PR61dYsqCBQ.m4a", "vcs", "fresh-105-fm"),
        ("VCPR", "https://audio.gtamusic.fun/stations/YC3pwio0fXc.m4a", "vcs", "vcpr"),
    ],
    "GTA 4 (2008)": [
        ("The Vibe 98.8", "https://audio.gtamusic.fun/stations/0oATCfERMV0.m4a", "iv", "the-vibe-98-8"),
        ("Liberty Rock Radio 97.8", "https://audio.gtamusic.fun/stations/7-XncPlc67s.m4a", "iv", "liberty-rock-radio"),
        ("Radio Broker", "https://audio.gtamusic.fun/stations/XCZQlOhIT1o.m4a", "iv", "radio-broker"),
        ("The Journey", "https://audio.gtamusic.fun/stations/rJvoeLBVccw.m4a", "iv", "the-journey"),
        ("Massive B Soundsystem 96.9", "https://audio.gtamusic.fun/stations/TjP8cGVqomo.m4a", "iv", "massive-b"),
        ("K109 The Studio", "https://audio.gtamusic.fun/stations/2FtTnv_hLmE.m4a", "iv", "k109-the-studio"),
        ("WKTT Radio", "https://audio.gtamusic.fun/stations/VR2kgSlgXSk.m4a", "iv", "wktt"),
        ("Liberty City Hardcore", "https://audio.gtamusic.fun/stations/STobvX5-i9I.m4a", "iv", "liberty-city-hardcore"),
        ("The Beat 102.7", "https://audio.gtamusic.fun/stations/TcU3f6OX6gA.m4a", "iv", "the-beat-102-7"),
        ("Jazz Nation Radio 108.5", "https://audio.gtamusic.fun/stations/3K51DawYRwI.m4a", "iv", "jazz-nation-radio"),
        ("Electro-Choc", "https://audio.gtamusic.fun/stations/xOC0GwunvgA.m4a", "iv", "electro-choc"),
        ("San Juan Sounds", "https://audio.gtamusic.fun/stations/hB71o1Va_R8.m4a", "iv", "san-juan-sounds"),
        ("The Classics 104.1", "https://audio.gtamusic.fun/stations/6Esu5VZwB1s.m4a", "iv", "the-classics-104-1"),
        ("IF99 International Funk", "https://audio.gtamusic.fun/stations/4XyglHX42S8.m4a", "iv", "if99"),
        ("Tuff Gong Radio", "https://audio.gtamusic.fun/stations/MPKJd0lcolY.m4a", "iv", "tuff-gong-radio"),
        ("Fusion FM", "https://audio.gtamusic.fun/stations/6V4U3FyneYc.m4a", "iv", "fusion-fm"),
        ("Vladivostok FM", "https://audio.gtamusic.fun/stations/PWvpbK27bT0.m4a", "iv", "vladivostok-fm"),
        ("Public Liberty Radio", "https://audio.gtamusic.fun/stations/bi4eSyVb5XY.m4a", "iv", "public-liberty-radio"),
        ("Integrity 2.0", "https://audio.gtamusic.fun/stations/i_G2VDtuP4s.m4a", "iv", "integrity-2-0"),
        ("Vice City FM", "https://audio.gtamusic.fun/stations/JNQkffG6FZI.m4a", "iv", "vice-city-fm"),
        ("RamJam FM", "https://audio.gtamusic.fun/stations/TNPnzSJw9DE.m4a", "iv", "ramjam-fm"),
        ("Self-Actualization FM", "https://audio.gtamusic.fun/stations/IVGWMbjsAow.m4a", "iv", "self-actualization-fm"),
    ],
    "GTA Chinatown Wars (2009)": [
        ("Sinowav FM", "https://audio.gtamusic.fun/stations/jwAxubeaUPo.m4a", "ctw", "sinowav-fm"),
        ("DFA", "https://audio.gtamusic.fun/stations/RsZSlRJ_haY.m4a", "ctw", "dfa"),
        ("Turntables on the Hudson", "https://audio.gtamusic.fun/stations/VVy6Ayg7Rd8.m4a", "ctw", "turntables-on-the-hudson"),
        ("Tortoise", "https://audio.gtamusic.fun/stations/i59OkaF9h0k.m4a", "ctw", "tortoise"),
        ("Anvil", "https://audio.gtamusic.fun/stations/5bdCwPMBpeI.m4a", "ctw", "anvil"),
        ("Truth & Soul", "https://audio.gtamusic.fun/stations/e8siqui1Cbg.m4a", "ctw", "truth-and-soul"),
        ("DJ Khalil", "https://audio.gtamusic.fun/stations/GjycUjFvy4c.m4a", "ctw", "dj-khalil"),
        ("Prairie Cartel", "https://audio.gtamusic.fun/stations/L4Rzc1l3Oc0.m4a", "ctw", "prairie-cartel"),
        ("Deadmau5", "https://audio.gtamusic.fun/stations/Am-OjMO4xok.m4a", "ctw", "deadmau5"),
        ("Ticklah", "https://audio.gtamusic.fun/stations/43SOTopgGW4.m4a", "ctw", "ticklah"),
        ("Alchemist", "https://audio.gtamusic.fun/stations/bPdpC1AtJ_A.m4a", "ctw", "alchemist"),
    ],
    "GTA 5 / Online (2013)": [
        ("Los Santos Rock Radio", "https://audio.gtamusic.fun/stations/xhXAJD_Q8uU.m4a", "v", "los-santos-rock-radio"),
        ("Non-Stop-Pop FM", "https://audio.gtamusic.fun/stations/Fjp0wu3lEHk.m4a", "v", "non-stop-pop-fm"),
        ("Radio Los Santos", "https://audio.gtamusic.fun/stations/C3_FSXZtRe8.m4a", "v", "radio-los-santos"),
        ("Channel X", "https://audio.gtamusic.fun/stations/HHG44PJ0oyo.m4a", "v", "channel-x"),
        ("West Coast Talk Radio", "https://audio.gtamusic.fun/stations/mg2j-__J_5c.m4a", "v", "wctr"),
        ("Rebel Radio", "https://audio.gtamusic.fun/stations/HeLsaX1I5B4.m4a", "v", "rebel-radio"),
        ("Soulwax FM", "https://audio.gtamusic.fun/stations/EhsQZl8BFz8.m4a", "v", "soulwax-fm"),
        ("East Los FM", "https://audio.gtamusic.fun/stations/xTpsoTmhdNc.m4a", "v", "east-los-fm"),
        ("West Coast Classics", "https://audio.gtamusic.fun/stations/z0Wf3IuZnf0.m4a", "v", "west-coast-classics"),
        ("Blaine County Radio", "https://audio.gtamusic.fun/stations/HS1IG2uy1VE.m4a", "v", "blaine-county-radio"),
        ("Blue Ark", "https://audio.gtamusic.fun/stations/LRdjhqMYSGg.m4a", "v", "blue-ark"),
        ("Worldwide FM", "https://audio.gtamusic.fun/stations/GgIB2WClkwY.m4a", "v", "worldwide-fm"),
        ("FlyLo FM", "https://audio.gtamusic.fun/stations/3P-ux63rHkU.m4a", "v", "flylo-fm"),
        ("The Lowdown 91.1", "https://audio.gtamusic.fun/stations/RT9h-C24idQ.m4a", "v", "the-lowdown-91-1"),
        ("Radio Mirror Park", "https://audio.gtamusic.fun/stations/SDWHIACuuaQ.m4a", "v", "radio-mirror-park"),
        ("Space 103.2", "https://audio.gtamusic.fun/stations/6TnV43UWoqk.m4a", "v", "space-103-2"),
        ("Vinewood Boulevard Radio", "https://audio.gtamusic.fun/stations/5fnGyUc2eFs.m4a", "v", "vinewood-boulevard-radio"),
        ("The Lab", "https://audio.gtamusic.fun/stations/Xy75nA56vcc.m4a", "v", "the-lab"),
        ("blonded Los Santos 97.8 FM", "https://audio.gtamusic.fun/stations/-tVumJBaTWY.m4a", "v", "blonded-los-santos"),
        ("Los Santos Underground Radio", "https://audio.gtamusic.fun/stations/I2Xjuz-mnN0.m4a", "v", "los-santos-underground-radio"),
        ("iFruit Radio", "https://audio.gtamusic.fun/stations/fpvJaphZ2_g.m4a", "v", "ifruit-radio"),
        ("Still Slipping Los Santos", "https://audio.gtamusic.fun/stations/P3qixldzDow.m4a", "v", "still-slipping"),
        ("Kult FM 99.1", "https://audio.gtamusic.fun/stations/9cL6IDCtuzs.m4a", "v", "kult-fm"),
        ("The Music Locker", "https://audio.gtamusic.fun/stations/dBvMBYbUZFc.m4a", "v", "music-locker"),
        ("MOTOMAMI Los Santos", "https://audio.gtamusic.fun/stations/30uA_Hppzpc.m4a", "v", "motomami"),
    ],
    "GTA 6 (2026)": [
        ("Flash FM", "https://audio.gtamusic.fun/stations/p331__yVXW0.m4a", "vi", "flash-fm"),
        ("Cocoteo FM", "https://audio.gtamusic.fun/stations/FD186kT3-H4.m4a", "vi", "cocoteo-fm"),
        ("Dirty South Classics", "https://audio.gtamusic.fun/stations/6x0mbfqxkJU.m4a", "vi", "dirty-south-classics"),
        ("Back Country Radio", "https://audio.gtamusic.fun/stations/zraN7Fv0GJM.m4a", "vi", "back-country-radio"),
        ("AfroBank FM", "https://audio.gtamusic.fun/stations/7vuW7yNLUnQ.m4a", "vi", "afrobank-fm"),
        ("The Chamber 106.6", "https://audio.gtamusic.fun/stations/fqMm_h9VKPc.m4a", "vi", "the-chamber-106-6"),
        ("Vice City FM", "https://audio.gtamusic.fun/stations/ZF_ae0Nyb5A.m4a", "vi", "vice-city-fm"),
        ("V-Rock", "https://audio.gtamusic.fun/stations/-RwK09PE-lw.m4a", "vi", "v-rock"),
        ("Emotion 98.3", "https://audio.gtamusic.fun/stations/lRnmUTFZMBg.m4a", "vi", "emotion-98-3"),
        ("VCRR", "https://audio.gtamusic.fun/stations/LxdLqlBJIV0.m4a", "vi", "vcrr"),
        ("Honey FM", "https://audio.gtamusic.fun/stations/W_e5eUNgIqE.m4a", "vi", "honey-fm"),
        ("Stockyard FM", "https://audio.gtamusic.fun/stations/kyaZvQSUF4k.m4a", "vi", "stockyard-fm"),
        ("Worldwide FM", "https://audio.gtamusic.fun/stations/5EEEOXYH4f4.m4a", "vi", "worldwide-fm"),
        ("CircoLoco Records Radio", "https://audio.gtamusic.fun/stations/FOAnBR8LugM.m4a", "vi", "circoloco-records-radio"),
        ("Kaleidoscope FM", "https://audio.gtamusic.fun/stations/vSgT06Fwrb4.m4a", "vi", "kaleidoscope-fm"),
        ("Radio La Ola", "https://audio.gtamusic.fun/stations/GqLYAUj9Gco.m4a", "vi", "radio-la-ola"),
        ("Radio On-U", "https://audio.gtamusic.fun/stations/HCpVk2SHjTs.m4a", "vi", "radio-on-u"),
        ("Gloriana Blues Radio", "https://audio.gtamusic.fun/stations/9Rxk96-0pFM.m4a", "vi", "gloriana-blues-radio"),
        ("Leonida Jazz Radio", "https://audio.gtamusic.fun/stations/13V3vbCH4cw.m4a", "vi", "leonida-jazz-radio"),
        ("Symphony FM", "https://audio.gtamusic.fun/stations/adG_RoLgOfo.m4a", "vi", "symphony-fm"),
        ("The Vault Radio", "https://audio.gtamusic.fun/stations/GHQk-Ju5mME.m4a", "vi", "the-vault-radio"),
        ("WKTT", "https://audio.gtamusic.fun/stations/Yo0JCZsmN4E.m4a", "vi", "wktt"),
        ("The Wipe", "https://audio.gtamusic.fun/stations/ur_PsGA1D4U.m4a", "vi", "the-wipe"),
        ("The Sniper of La Perle", "https://audio.gtamusic.fun/stations/zYTQuZuzSqY.m4a", "vi", "the-sniper-of-la-perle"),
        ("Drunk Kings", "https://audio.gtamusic.fun/stations/7sqUadYuiyM.m4a", "vi", "drunk-kings"),
        ("Final Act", "https://audio.gtamusic.fun/stations/gzDouepDNR4.m4a", "vi", "final-act"),
        ("Fuck, Marry, Murder", "https://audio.gtamusic.fun/stations/yGq7Edtl-ps.m4a", "vi", "fuck-marry-murder"),
        ("The Safe Trap", "https://audio.gtamusic.fun/stations/r49m8lWlv2U.m4a", "vi", "the-safe-trap"),
        ("Vice City True Stories", "https://audio.gtamusic.fun/stations/B1pkLW8on_o.m4a", "vi", "vice-city-true-stories"),
    ],
}

# Build flat list for backwards compat with RADIO_STATIONS env override
def _build_flat_stations():
    flat = list(DEFAULT_STATIONS)
    for game, stations in GTA_STATIONS.items():
        for name, url, game_id, station_slug in stations:
            flat.append((f"{game} — {name}", url, game_id, station_slug))
    return flat


def _load_stations():
    raw = os.getenv("RADIO_STATIONS", "").strip()
    if not raw:
        # Include GTA stations by default (can be overridden with RADIO_STATIONS)
        return _build_flat_stations()
    out = []
    for pair in raw.split(","):
        if "=" in pair:
            name, url = pair.split("=", 1)
            if name.strip() and url.strip():
                out.append((name.strip(), url.strip()))
    return out or DEFAULT_STATIONS


STATIONS = _load_stations()
PAGE = 8


async def _resolve(url):
    """ffmpeg can't follow .pls/.m3u playlists, so fetch them and pull out the
    first real stream URL. Direct streams (.mp3/.aac/icecast/.m3u8) pass through."""
    low = url.lower().split("?")[0]
    if not (low.endswith(".pls") or (low.endswith(".m3u") and not low.endswith(".m3u8"))):
        return url

    def fetch():
        text = urllib.request.urlopen(url, timeout=12).read().decode("utf-8", "ignore")
        for line in text.splitlines():
            s = line.strip()
            if s.lower().startswith("file") and "=" in s:
                return s.split("=", 1)[1].strip()
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("http"):
                return s
        return url

    try:
        return await asyncio.to_thread(fetch)
    except Exception:
        return url


def _kb(page):
    page = max(0, min(page, (len(STATIONS) - 1) // PAGE))
    rows = [
        [InlineKeyboardButton(f"📻 {STATIONS[i][0][:52]}", callback_data=f"rd:{i}")]
        for i in range(page * PAGE, min((page + 1) * PAGE, len(STATIONS)))
    ]
    pages = (len(STATIONS) + PAGE - 1) // PAGE
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀", callback_data=f"rdp:{page - 1}"))
    if pages > 1:
        nav.append(InlineKeyboardButton(f"{page + 1}/{pages}", callback_data="rdnoop"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("▶", callback_data=f"rdp:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton("🗑 Close", callback_data="cls")])
    return InlineKeyboardMarkup(rows)


def _game_kb():
    """Keyboard for selecting a GTA game."""
    rows = [
        [InlineKeyboardButton("📁 GTA", callback_data="rdg:folder")],
        [InlineKeyboardButton("📁 All radios", callback_data="rdf:0")],
        [InlineKeyboardButton("🗑 Close", callback_data="cls")],
    ]
    return InlineKeyboardMarkup(rows)


def _gta_games_kb():
    """Keyboard showing all GTA games."""
    rows = [
        [InlineKeyboardButton(f"🎮 {game}", callback_data=f"rds:{idx}")]
        for idx, game in enumerate(GTA_STATIONS.keys())
    ]
    rows.append([InlineKeyboardButton("◀ Back", callback_data="rdgback")])
    rows.append([InlineKeyboardButton("🗑 Close", callback_data="cls")])
    return InlineKeyboardMarkup(rows)


def _station_kb(game_idx, page=0):
    """Keyboard for selecting a station within a game."""
    games = list(GTA_STATIONS.keys())
    game = games[game_idx]
    stations = GTA_STATIONS[game]
    start = page * PAGE
    end = min(start + PAGE, len(stations))
    rows = [
        [InlineKeyboardButton(f"📻 {stations[i][0][:52]}", callback_data=f"rdg:{game_idx}:{i}")]
        for i in range(start, end)
    ]
    pages = (len(stations) + PAGE - 1) // PAGE
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀", callback_data=f"rdsp:{game_idx}:{page - 1}"))
    if pages > 1:
        nav.append(InlineKeyboardButton(f"{page + 1}/{pages}", callback_data="rdnoop"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("▶", callback_data=f"rdsp:{game_idx}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton("◀ Back to games", callback_data="rdgback")])
    rows.append([InlineKeyboardButton("🗑 Close", callback_data="cls")])
    return InlineKeyboardMarkup(rows)


@Client.on_message(command(["radio", f"radio@{BOT_USERNAME}"]) & other_filters)
@errors
async def radio(c: Client, m: Message):
    await m.reply("📻 **Radio** — choose a game or browse all:", reply_markup=_game_kb())


# Active recordings: chat_id -> {proc, out, name, url, tracks, stop(Event), status, start}
RECORDING = {}
RECORD_MAX = 3600  # hard cap (1 hour)


def _dur(sec):
    sec = int(sec)
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _parse_time(s: str):
    """Parse a time string to int seconds. Accepts HH:MM:SS, MM:SS, Nh/Nm/Ns, or plain int."""
    s = s.strip()
    if ":" in s:
        parts = s.split(":")
        try:
            if len(parts) == 3:
                return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
            if len(parts) == 2:
                return int(parts[0]) * 60 + int(parts[1])
        except ValueError:
            pass
        return None
    if s and s[-1] in "hms":
        try:
            return int(s[:-1]) * {"h": 3600, "m": 60, "s": 1}[s[-1]]
        except ValueError:
            return None
    try:
        return int(s)
    except ValueError:
        return None


def _rec_caption(name, tracks, secs, icon="🎙"):
    cap = f"{icon} **{name[:60]}** · {_dur(secs)}"
    if tracks:
        cap += "\n\n**Tracklist:**\n" + "\n".join(f"{i + 1}. {t}" for i, t in enumerate(tracks))
    return cap[:1024]


_rec_kb = InlineKeyboardMarkup([[InlineKeyboardButton("⏹ Stop & send", callback_data="recstop")]])


async def _begin_record(c: Client, chat_id, secs, send_status, start_secs=None, thread_id=None):
    """Start a recording of whatever is playing. send_status(text, markup) sends
    the status message and returns it — lets /record and the panel button share
    this, replying inline vs sending into the chat respectively.
    start_secs: seek to this position before recording (local files only; ignored for live streams)."""
    if chat_id in RECORDING:
        return await send_status("🔴 already recording — tap **⏹ Stop & send** (or /stoprec).", None)
    q = get_queue(chat_id)
    if not q:
        return await send_status("❌ nothing is playing to record.", None)
    name, url, typ = q[0][0], q[0][1], q[0][3]
    is_video = (typ == "Video")
    is_http = str(url).startswith("http")
    # Local files: start at the current playback position and pace at realtime
    # (-re) so "stop" captures exactly what you've watched/heard since you began.
    # Live http streams are already realtime, so neither flag is needed.
    pre = []
    gopts = []   # ffmpeg global opts before -i (e.g. -vaapi_device)
    not_downloaded_yet = False
    if not is_http:
        dur = await _probe_duration(url)
        if start_secs is not None:
            pos = start_secs
            if dur > 0:
                if pos >= int(dur):
                    return await send_status("❌ start time is beyond the end of the track.", None)
                pos = min(pos, int(dur) - 2)
            # Warn if the requested start is ahead of the playback head — yt-dlp
            # downloads linearly, so that part of the file may not exist yet.
            cur = await current_position(chat_id, url)
            not_downloaded_yet = pos > cur + 5
        else:
            pos = await current_position(chat_id, url)
            # A seek past EOF yields an empty 0:00 file — clamp into the media.
            if dur > 0:
                pos = max(0, min(pos, int(dur) - 2))
        log.info("record %s: video=%s pos=%ss dur=%ss", chat_id, is_video, pos, int(dur) if dur else "?")
        pre += ["-ss", str(int(pos)), "-re"]
    if is_video:
        out = os.path.join("downloads", f"rec_{chat_id}.mp4")
        # Telegram plays H.264 everywhere but not HEVC/VP9 reliably (an HEVC source
        # showed up audio-only). So copy the video only when it's already H.264,
        # otherwise re-encode to H.264 720p (keeps up at realtime). Audio is always
        # re-encoded to AAC — library MKVs are often E-AC3, which can't be copied
        # into mp4. Map first video+audio so extra tracks don't break the mux.
        vcodec = await _probe_vcodec(url)
        if vcodec == "h264":
            venc, how = ["-c:v", "copy"], "copy"
        elif TRANSCODE_HWACCEL == "vaapi":
            # GPU encode: software-decode HEVC, upload, scale + encode on the GPU.
            # Keeps the CPU free so recording doesn't stutter the live stream.
            # -bf 0 (no B-frames) avoids the reorder delay that otherwise leaves
            # audio ~80ms ahead of the video.
            gopts = ["-vaapi_device", "/dev/dri/renderD128"]
            venc = ["-vf", "format=nv12,hwupload,scale_vaapi=w=-2:h=720",
                    "-c:v", "h264_vaapi", "-qp", "24", "-bf", "0"]
            how = "vaapi h264"
        else:
            venc = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                    "-vf", "scale=-2:720", "-pix_fmt", "yuv420p", "-bf", "0", "-fps_mode", "cfr"]
            how = "cpu h264"
        log.info("record %s: source video codec=%s (%s)", chat_id, vcodec or "?", how)
        # -af aresample keeps the audio clock locked to the video (start at 0).
        args = ["-i", url, "-t", str(secs), "-map", "0:v:0", "-map", "0:a:0",
                *venc, "-af", "aresample=async=1:first_pts=0", "-c:a", "aac", "-b:a", "160k",
                "-movflags", "+frag_keyframe+empty_moov+default_base_moof", out]
    else:
        out = os.path.join("downloads", f"rec_{chat_id}.ogg")
        args = ["-i", url, "-t", str(secs), "-vn", "-ac", "1",
                "-c:a", "libopus", "-b:a", "64k", out]
    errlog = os.path.join("downloads", f"rec_{chat_id}.log")
    errf = open(errlog, "w")
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-nostdin", *gopts, *pre, *args,
            stdout=asyncio.subprocess.DEVNULL, stderr=errf,
        )
    finally:
        errf.close()  # the child keeps its own dup of the fd
    track0 = None
    if not is_video and is_http:
        track0 = (await asyncio.to_thread(_icy_metadata, url)).get("title")
    kind = "video" if is_video else "audio"
    if start_secs is not None and not is_http:
        range_note = f"\n⏱ `{_dur(start_secs)}` → `{_dur(start_secs + secs)}`"
        if not_downloaded_yet:
            range_note += "\n⚠️ _Start is ahead of playback — file may not be downloaded that far yet._"
    elif start_secs is not None:
        range_note = f"\n_(start offset ignored for live streams — recording {_dur(secs)} from now)_"
    else:
        range_note = ""
    status = await send_status(
        f"🔴 **Recording {kind}** `{name[:50]}`…{range_note}\n"
        f"Tap **⏹ Stop & send** when done (auto-stops at {_dur(secs)}).",
        _rec_kb,
    )
    RECORDING[chat_id] = {
        "proc": proc, "out": out, "name": name, "url": url, "video": is_video,
        "tracks": [track0] if track0 else [], "stop": asyncio.Event(),
        "status": status, "start": time.time(), "errlog": errlog, "thread_id": thread_id,
    }
    asyncio.ensure_future(_record_watch(c, chat_id))


@Client.on_message(command(["record", f"record@{BOT_USERNAME}", "rec"]) & other_filters)
@errors
@authorized_users_only
async def record_cmd(c: Client, m: Message):
    start_secs = None
    secs = RECORD_MAX
    args = m.command[1:]

    if len(args) >= 2:
        t0 = _parse_time(args[0])
        t1 = _parse_time(args[1])
        if t0 is None or t1 is None or t1 <= t0:
            return await m.reply(
                "❌ Invalid times. Examples:\n"
                "• `/record` — record now\n"
                "• `/record 30m` — record for 30 minutes\n"
                "• `/record 01:30:00 02:00:00` — clip from 1 h 30 m to 2 h",
                quote=True,
            )
        start_secs = t0
        secs = t1 - t0
    elif len(args) == 1:
        t = _parse_time(args[0])
        if t is not None:
            secs = max(1, min(RECORD_MAX, t))

    async def send(text, markup=None):
        return await m.reply(text, reply_markup=markup)

    thread_id = m.message_thread_id if getattr(m, "topic_message", False) else None
    await _begin_record(c, m.chat.id, secs, send, start_secs=start_secs, thread_id=thread_id)


@Client.on_callback_query(filters.regex(r"^rectoggle$"))
@errors_cb
async def rectoggle_cb(c: Client, query: CallbackQuery):
    chat_id = query.message.chat.id
    thread_id = getattr(query.message, "message_thread_id", None)
    member = await c.get_chat_member(chat_id, query.from_user.id)
    if not can_manage_vc(member):
        return await query.answer("💡 admins (manage video chats) only", show_alert=True)
    if chat_id in RECORDING:   # toggle: already recording -> stop & send
        RECORDING[chat_id]["stop"].set()
        return await query.answer("⏹ stopping & sending…")
    await query.answer("⏺ recording…")

    async def send(text, markup=None):
        return await c.send_message(chat_id, text, reply_markup=markup, message_thread_id=thread_id)

    await _begin_record(c, chat_id, RECORD_MAX, send, thread_id=thread_id)


async def _remux_faststart(src):
    """Copy a fragmented-mp4 recording into a normal faststart mp4 (correct moov /
    duration so Telegram plays it). Returns the new path, or None on failure."""
    dst = src[:-4] + "_final.mp4" if src.endswith(".mp4") else src + "_final.mp4"
    try:
        p = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-nostdin", "-i", src, "-c", "copy", "-movflags", "+faststart", dst,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(p.wait(), 120)
        if p.returncode == 0 and os.path.exists(dst) and os.path.getsize(dst) > 0:
            return dst
    except Exception:
        pass
    return None


async def _record_watch(c: Client, chat_id):
    rec = RECORDING.get(chat_id)
    if not rec:
        return
    proc, url = rec["proc"], rec["url"]
    thread_id = rec.get("thread_id")
    while True:
        if not rec["video"] and str(url).startswith("http"):
            t = (await asyncio.to_thread(_icy_metadata, url)).get("title")
            if t and t not in rec["tracks"]:
                rec["tracks"].append(t)
        try:
            await asyncio.wait_for(rec["stop"].wait(), timeout=15)
        except asyncio.TimeoutError:
            pass
        if rec["stop"].is_set() or proc.returncode is not None:
            break
    if RECORDING.pop(chat_id, None) is None:   # someone else finalized
        return
    if proc.returncode is None:
        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), 10)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    try:
        await rec["status"].delete()
    except Exception:
        pass
    out = rec["out"]
    # surface ffmpeg's reason if the capture produced nothing useful
    errlog = rec.get("errlog")
    tail = ""
    if errlog and os.path.exists(errlog):
        try:
            with open(errlog) as f:
                tail = f.read()[-600:]
        except OSError:
            pass
        try:
            os.remove(errlog)
        except OSError:
            pass
    # a valid recording is more than just an mp4 header (~a few KB)
    if not (os.path.exists(out) and os.path.getsize(out) > 4096):
        log.warning("record %s produced no content. ffmpeg tail:\n%s", chat_id, tail)
        try:
            os.remove(out)
        except OSError:
            pass
        return await c.send_message(chat_id, "🚫 recording produced no content — check the bot logs.",
                                    message_thread_id=thread_id)
    secs = time.time() - rec["start"]
    if rec["video"]:
        cap = _rec_caption(rec["name"], [], secs, icon="🎬")
        # The recording is a fragmented mp4 (survives the SIGTERM stop), but its
        # moov reports the wrong duration so Telegram shows 0:00 / no content.
        # Remux to a normal faststart mp4 (copy, fast) so it plays as a video.
        send_path = await _remux_faststart(out) or out
        try:
            await c.send_video(chat_id, send_path, caption=cap, supports_streaming=True, message_thread_id=thread_id)
        except Exception as e:
            await c.send_message(chat_id, f"🚫 couldn't send the recording: `{e}`", message_thread_id=thread_id)
        if send_path != out:
            try:
                os.remove(send_path)
            except OSError:
                pass
    else:
        cap = _rec_caption(rec["name"], rec["tracks"], secs)
        try:
            await c.send_voice(chat_id, out, caption=cap, message_thread_id=thread_id)
        except Exception:
            try:
                await c.send_audio(chat_id, out, caption=cap, title=rec["name"][:60], message_thread_id=thread_id)
            except Exception as e:
                await c.send_message(chat_id, f"🚫 couldn't send the recording: `{e}`", message_thread_id=thread_id)
    try:
        os.remove(out)
    except OSError:
        pass


@Client.on_callback_query(filters.regex(r"^recstop$"))
@errors_cb
async def recstop_cb(c: Client, query: CallbackQuery):
    chat_id = query.message.chat.id
    rec = RECORDING.get(chat_id)
    if not rec:
        return await query.answer("not recording", show_alert=True)
    member = await c.get_chat_member(chat_id, query.from_user.id)
    if not can_manage_vc(member):
        return await query.answer("💡 admins (manage video chats) only", show_alert=True)
    rec["stop"].set()
    await query.answer("⏹ stopping & sending…")


@Client.on_message(command(["stoprec", f"stoprec@{BOT_USERNAME}"]) & other_filters)
@errors
@authorized_users_only
async def stoprec_cmd(c: Client, m: Message):
    rec = RECORDING.get(m.chat.id)
    if not rec:
        return await m.reply("❌ not recording.")
    rec["stop"].set()
    await m.reply("⏹ stopping & sending…")


@Client.on_callback_query(filters.regex(r"^rdnoop$"))
@errors_cb
async def radio_noop(_, query: CallbackQuery):
    await query.answer()


@Client.on_callback_query(filters.regex(r"^rdp:"))
@errors_cb
async def radio_page(_, query: CallbackQuery):
    page = int(query.data.split(":")[1])
    await query.edit_message_text("📻 **Radio** — pick a station:", reply_markup=_kb(page))


@Client.on_callback_query(filters.regex(r"^rdgback$"))
@errors_cb
async def radio_game_back(_, query: CallbackQuery):
    await query.edit_message_text("📻 **Radio** — choose a folder:", reply_markup=_game_kb())


@Client.on_callback_query(filters.regex(r"^rdg:folder$"))
@errors_cb
async def radio_gta_folder(_, query: CallbackQuery):
    await query.edit_message_text("📻 **GTA** — choose a game:", reply_markup=_gta_games_kb())


@Client.on_callback_query(filters.regex(r"^rds:(\d+)$"))
@errors_cb
async def radio_game_select(_, query: CallbackQuery):
    game_idx = int(query.data.split(":")[1])
    games = list(GTA_STATIONS.keys())
    game = games[game_idx]
    await query.edit_message_text(f"📻 **{game}** — pick a station:", reply_markup=_station_kb(game_idx, 0))


@Client.on_callback_query(filters.regex(r"^rdsp:(\d+):(\d+)$"))
@errors_cb
async def radio_station_page(_, query: CallbackQuery):
    parts = query.data.split(":")
    game_idx = int(parts[1])
    page = int(parts[2])
    games = list(GTA_STATIONS.keys())
    game = games[game_idx]
    await query.edit_message_text(f"📻 **{game}** — pick a station:", reply_markup=_station_kb(game_idx, page))


@Client.on_callback_query(filters.regex(r"^rdg:(\d+):(\d+)$"))
@errors_cb
async def radio_station_select(c: Client, query: CallbackQuery):
    parts = query.data.split(":")
    game_idx = int(parts[1])
    station_idx = int(parts[2])
    games = list(GTA_STATIONS.keys())
    game = games[game_idx]
    station_data = GTA_STATIONS[game][station_idx]
    name, url, game_id, station_slug = station_data
    art_url = f"https://gtamusic.fun/logos/{game_id}/{station_slug}.webp"
    chat_id = query.message.chat.id
    thread_id = getattr(query.message, "message_thread_id", None)
    member = await c.get_chat_member(chat_id, query.from_user.id)
    if not can_manage_vc(member):
        return await query.answer("💡 admins (manage video chats) only", show_alert=True)
    ok, reason = await ensure_assistant_in_chat(c, chat_id)
    if not ok:
        return await query.answer(f"❌ {reason}"[:190], show_alert=True)
    await query.answer("tuning in…")
    await query.edit_message_text(f"📻 tuning **{name[:60]}**…")
    stream = await _resolve(url)
    card_img = await asyncio.to_thread(_render_card, name, art_url)
    try:
        await drop_stale_queue(chat_id)
        if card_img:
            await _play_retry(chat_id, MediaStream(
                card_img, audio_path=stream,
                video_parameters=VideoQuality.SD_480p, audio_parameters=AudioQuality.HIGH,
            ))
        else:
            await _play_retry(chat_id, MediaStream(stream, video_flags=MediaStream.Flags.IGNORE))
        clear_queue(chat_id)
        add_to_queue(chat_id, name[:70], stream, url, "Audio", 0)
        set_live(chat_id, True)
        set_active_thread(chat_id, thread_id)
    except Exception as e:
        msg = str(e)
        if "CreateGroupCall" in msg or "CHAT_ADMIN_REQUIRED" in msg:
            return await query.edit_message_text(
                "🚫 **No voice chat is open, and I can't start one here.**\n\n"
                "Starting a voice chat must be done by the **assistant account**, which "
                "isn't an admin in this group. Either:\n"
                "• **start the voice chat manually** first, then try again, or\n"
                "• make the **assistant an admin** (with *Manage video chats*), "
                "then `/userbotjoin` and retry."
            )
        return await query.edit_message_text(f"🚫 error: `{e}`")
    track = (await asyncio.to_thread(_icy_metadata, stream)).get("title")
    try:
        await query.message.delete()
    except Exception:
        pass
    card = await c.send_photo(chat_id, card_img or RADIO_IMG, caption=_caption(name, track), reply_markup=control_panel,
                              message_thread_id=thread_id)
    RADIO[chat_id] = {"msg": card, "stream": stream, "name": name, "track": track,
                      "last": _caption(name, track), "card": card_img, "art_url": art_url}


@Client.on_callback_query(filters.regex(r"^rdf:"))
@errors_cb
async def radio_flat_list(_, query: CallbackQuery):
    page = int(query.data.split(":")[1])
    await query.edit_message_text("📻 **Radio** — pick a station:", reply_markup=_kb(page))


async def _play_retry(chat_id, stream, tries=2, delay=2.5):
    """call_py.play() with one retry. Both DNS hiccups on the stream host and
    Telegram's transient INTERDC_X_CALL_ERROR on JoinGroupCall tend to clear
    on a second attempt a couple seconds later."""
    for attempt in range(tries):
        try:
            return await call_py.play(chat_id, stream)
        except Exception:
            if attempt == tries - 1:
                raise
            log.warning("radio play() failed for %s, retrying in %ss", chat_id, delay, exc_info=True)
            await asyncio.sleep(delay)


@Client.on_callback_query(filters.regex(r"^rd:"))
@errors_cb
async def radio_tune(c: Client, query: CallbackQuery):
    try:
        station_data = STATIONS[int(query.data.split(":")[1])]
    except (ValueError, IndexError):
        return await query.answer("list changed — reopen /radio", show_alert=True)
    # station_data can be (name, url) or (name, url, game_id, station_slug)
    if len(station_data) == 4:
        name, url, game_id, station_slug = station_data
        art_url = f"https://gtamusic.fun/logos/{game_id}/{station_slug}.webp"
    else:
        name, url = station_data
        art_url = None
    chat_id = query.message.chat.id
    thread_id = getattr(query.message, "message_thread_id", None)
    member = await c.get_chat_member(chat_id, query.from_user.id)
    if not can_manage_vc(member):
        return await query.answer("💡 admins (manage video chats) only", show_alert=True)
    ok, reason = await ensure_assistant_in_chat(c, chat_id)
    if not ok:
        return await query.answer(f"❌ {reason}"[:190], show_alert=True)
    await query.answer("tuning in…")
    await query.edit_message_text(f"📻 tuning **{name[:60]}**…")
    stream = await _resolve(url)
    card_img = await asyncio.to_thread(_render_card, name, art_url)
    try:
        await drop_stale_queue(chat_id)
        if card_img:
            # stream the still placeholder as the VC video + radio as audio
            await _play_retry(chat_id, MediaStream(
                card_img, audio_path=stream,
                video_parameters=VideoQuality.SD_480p, audio_parameters=AudioQuality.HIGH,
            ))
        else:
            await _play_retry(chat_id, MediaStream(stream, video_flags=MediaStream.Flags.IGNORE))
        clear_queue(chat_id)  # radio takes over — it's a single live stream
        add_to_queue(chat_id, name[:70], stream, url, "Audio", 0)
        set_live(chat_id, True)
        set_active_thread(chat_id, thread_id)
    except Exception as e:
        msg = str(e)
        if "CreateGroupCall" in msg or "CHAT_ADMIN_REQUIRED" in msg:
            return await query.edit_message_text(
                "🚫 **No voice chat is open, and I can't start one here.**\n\n"
                "Starting a voice chat must be done by the **assistant account**, which "
                "isn't an admin in this group. Either:\n"
                "• **start the voice chat manually** first, then try again, or\n"
                "• make the **assistant an admin** (with *Manage video chats*), "
                "then `/userbotjoin` and retry."
            )
        return await query.edit_message_text(f"🚫 error: `{e}`")
    # now-playing photo card, refreshed by radio_updater()
    track = (await asyncio.to_thread(_icy_metadata, stream)).get("title")
    try:
        await query.message.delete()
    except Exception:
        pass
    card = await c.send_photo(chat_id, card_img or RADIO_IMG, caption=_caption(name, track), reply_markup=control_panel,
                              message_thread_id=thread_id)
    RADIO[chat_id] = {"msg": card, "stream": stream, "name": name, "track": track,
                      "last": _caption(name, track), "card": card_img, "art_url": art_url}


async def replay_radio_at_gain(chat_id, vol):
    """Re-tune the current radio station at the given gain (0-… , 1.0 = 100%),
    preserving the still-image video card. Returns False if not on radio."""
    st = RADIO.get(chat_id)
    if not st:
        return False
    af = f"--audio ---mid -af volume={max(0.0, vol):.3f}"
    card = st.get("card")
    if card:
        await call_py.play(chat_id, MediaStream(
            card, audio_path=st["stream"],
            video_parameters=VideoQuality.SD_480p, audio_parameters=AudioQuality.HIGH,
            ffmpeg_parameters=af,
        ))
    else:
        await call_py.play(chat_id, MediaStream(
            st["stream"], video_flags=MediaStream.Flags.IGNORE, ffmpeg_parameters=af,
        ))
    return True


async def radio_updater():
    """Refresh the now-playing track on active radio cards every ~25s; drop the
    card once the chat is no longer playing that station."""
    while True:
        await asyncio.sleep(25)
        for chat_id in list(RADIO.keys()):
            st = RADIO[chat_id]
            q = get_queue(chat_id)
            if not q or q[0][1] != st["stream"]:   # station changed / stopped
                RADIO.pop(chat_id, None)
                continue
            track = (await asyncio.to_thread(_icy_metadata, st["stream"])).get("title")
            st["track"] = track
            cap = _caption(st["name"], track)
            if cap != st.get("last"):
                st["last"] = cap
                try:
                    await st["msg"].edit_caption(cap, reply_markup=control_panel)
                except Exception:
                    pass
