#!/usr/bin/env python3
"""
Samsung TV Plus M3U and EPG Generator for TiviMate
Generates static .m3u playlist and .xml EPG files for use with TiviMate IPTV player
"""

import os
import re
import json
import gzip
import html
import requests
from datetime import datetime
from io import BytesIO
from urllib.parse import quote

# Configuration
APP_URL = 'https://i.mjh.nz/SamsungTVPlus/.channels.json.gz'
EPG_URL = 'https://i.mjh.nz/SamsungTVPlus/{region}.xml.gz'
PLAYBACK_URL = 'https://jmp2.uk/{slug}'
TIMEOUT = (10, 30)  # connect, read timeouts
OUTPUT_DIR = 'output'
PLAYLIST_FILE = 'samsung_tvplus.m3u'
EPG_FILE = 'samsung_tvplus.xml.gz'   # gzipped: the plain guide outgrew GitHub's 100 MB file limit

# Default settings - can be overridden by environment variables
DEFAULT_REGIONS = os.getenv('REGIONS', 'all')  # comma-separated regions or 'all'
DEFAULT_GROUPS = os.getenv('GROUPS', '')  # comma-separated groups to include (empty = all)
INCLUDE_DRM = os.getenv('INCLUDE_DRM', 'true').lower() == 'true'
START_CHNO = int(os.getenv('START_CHNO', '1'))  # Starting channel number
SORT_BY = os.getenv('SORT_BY', 'chno')  # 'chno' or 'name'
# group-title: 'country' (default) = one group per country, e.g. "United States";
#              'country_genre' = "United States | News"; 'genre' = Samsung's own genre
GROUP_BY = os.getenv('GROUP_BY', 'country')
# The old Google-Script playlist never tagged names with " [DRM]"; adding it would rename
# those channels and break TiviMate favourites, so it's off by default.
DRM_NAME_TAG = os.getenv('DRM_NAME_TAG', 'false').lower() == 'true'

REGION_NAMES = {
    'us': 'United States', 'ca': 'Canada', 'gb': 'United Kingdom', 'de': 'Germany',
    'at': 'Austria', 'ch': 'Switzerland', 'fr': 'France', 'es': 'Spain', 'it': 'Italy',
    'in': 'India', 'kr': 'South Korea',
}
# ── VPN-free swaps ───────────────────────────────────────────────────────────
# Channels that won't play from outside their country (per GEO_CENSUS, made on
# Taqi's phone in Jeddah with the VPN off by ~/stvpcensus.sh) get their stream
# swapped for the SAME channel (exact name match) from a source that plays
# VPN-free: Plex direct links, AltPluto, Rockyou/Roku. tvg-id stays Samsung's, so
# the Samsung guide still applies. Anything unmatched keeps its jmp2.uk link.
LOCAL_LOGOS_FILE = 'local_logos.json'  # id -> logo URL, used only where Matt's logo is blank


def load_local_logos():
    try:
        with open(LOCAL_LOGOS_FILE, encoding='utf-8') as f:
            return {k: v for k, v in json.load(f).items() if v}
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"{LOCAL_LOGOS_FILE} unreadable ({e}) - no local logos")
        return {}


def apply_local_logos(channels, local):
    """Fill blank logos from local_logos.json; never replace one Matt provides.
    Returns {id: url} of the logos filled (the guide's <channel> icons get the same)."""
    filled = {}
    for cid, ch in channels.items():
        if not (ch.get('logo') or '').strip() and local.get(cid):
            ch['logo'] = filled[cid] = local[cid]
    none = sum(1 for ch in channels.values() if not (ch.get('logo') or '').strip())
    print(f"Local logos: {len(filled)} channels got a logo from {LOCAL_LOGOS_FILE}; "
          f"{none} of {len(channels)} still have none")
    return filled


VPN_FREE_SWAPS = os.getenv('VPN_FREE_SWAPS', 'true').lower() == 'true'
GEO_CENSUS = 'geo_census.tsv'          # id <TAB> http code <TAB> host <TAB> name
PLEX_DIRECT_URL = 'https://raw.githubusercontent.com/s-digweed/PlexTV/main/direct_urls.json'
ALTPLUTO_URL = 'https://raw.githubusercontent.com/s-digweed/AltPluto/main/output/pluto_{cc}.m3u'
ROKU_URL = 'https://raw.githubusercontent.com/s-digweed/Rockyou/main/roku.m3u'
# Samsung region -> AltPluto playlist (same-language feed first, US as fallback)
ALTPLUTO_REGION = {'us': 'us', 'ca': 'ca', 'gb': 'uk', 'de': 'de', 'at': 'de', 'ch': 'de',
                   'fr': 'fr', 'es': 'es', 'it': 'it'}
SWAP_REPORT = 'vpn_free_swaps.txt'

# playlist order of the countries (anything else follows alphabetically)
REGION_ORDER = ['us', 'ca', 'gb', 'de', 'at', 'ch', 'fr', 'es', 'it', 'in', 'kr']

def download_and_decompress(url):
    """Download and decompress gzipped content from URL"""
    print(f"Downloading {url}...")
    response = requests.get(url, timeout=TIMEOUT)
    response.raise_for_status()
    
    # Decompress gzipped content
    with gzip.GzipFile(fileobj=BytesIO(response.content)) as gz:
        return gz.read()

def get_channel_data():
    """Download and parse Samsung TV Plus channel data"""
    json_data = download_and_decompress(APP_URL)
    return json.loads(json_data)

def get_epg_data(region='all'):
    """Download EPG data for specified region"""
    url = EPG_URL.format(region=region)
    return download_and_decompress(url)

def filter_channels(data, regions, groups):
    """Filter channels based on regions and groups"""
    if regions == ['all']:
        regions = list(data['regions'].keys())
    
    channels = {}
    for region in regions:
        if region in data['regions']:
            region_channels = data['regions'][region].get('channels', {})
            for cid, ch in region_channels.items():
                if cid not in channels:            # first region listed keeps the channel
                    channels[cid] = {**ch, '_region': region}
    
    # Filter by groups if specified
    if groups:
        filtered_channels = {}
        for channel_id, channel in channels.items():
            if channel.get('group', '').lower() in [g.lower() for g in groups]:
                filtered_channels[channel_id] = channel
        channels = filtered_channels
    
    return channels


# ── VPN-free swap helpers ────────────────────────────────────────────────────
def _norm_name(name):
    name = re.sub(r'\s*\[DRM\]', '', name or '').lower().replace('&', 'and')
    name = re.sub(r'\bpluto tv\b', '', name)
    return re.sub(r'[^a-z0-9]', '', name)


def _m3u_name_map(text):
    """{normalized channel name: stream url} from an M3U (first entry wins)."""
    out, lines = {}, (text or '').splitlines()
    for i, line in enumerate(lines):
        if line.startswith('#EXTINF') and i + 1 < len(lines) and lines[i + 1].startswith('http'):
            m = re.search(r'"\s*,(.*)$', line)          # display name = text after the last attribute
            name = m.group(1) if m else line.split(',', 1)[-1]
            out.setdefault(_norm_name(name), lines[i + 1].strip())
    return out


def _get_text(url):
    try:
        r = requests.get(url, timeout=TIMEOUT)
        return r.text if r.status_code == 200 else None
    except Exception as e:
        print(f"  swap source unavailable: {url} ({e})")
        return None


CENSUS = {}   # id -> (http code, video host), filled by load_geo_blocked()


def load_geo_blocked():
    """Samsung channel ids that did NOT return 200 from outside their country."""
    try:
        with open(GEO_CENSUS, encoding='utf-8') as f:
            rows = [l.rstrip('\n').split('\t') for l in f if l.strip()]
    except FileNotFoundError:
        print(f"  no {GEO_CENSUS} in repo - VPN-free swaps skipped")
        return set()
    for r in rows:
        if len(r) > 2:
            CENSUS[r[0]] = (r[1], r[2])
    return {r[0] for r in rows if len(r) > 1 and r[1] != '200'}


def load_swap_sources():
    plex = {}
    txt = _get_text(PLEX_DIRECT_URL)
    if txt:
        try:
            for v in json.loads(txt).values():
                if v.get('url') and v.get('name'):
                    plex.setdefault(_norm_name(v['name']), v['url'])
        except Exception as e:
            print(f"  Plex direct_urls.json unreadable ({e})")
    pluto = {cc: _m3u_name_map(_get_text(ALTPLUTO_URL.format(cc=cc)))
             for cc in sorted(set(ALTPLUTO_REGION.values()))}
    roku = _m3u_name_map(_get_text(ROKU_URL))
    print(f"  swap sources: Plex {len(plex)}, AltPluto {sum(len(v) for v in pluto.values())}, Roku {len(roku)}")
    return plex, pluto, roku


def find_swaps(channel, sources):
    """Every VPN-free copy of this channel, best source first: [(url, label), ...]."""
    plex, pluto, roku = sources
    key = _norm_name(channel['name'])
    out = []
    if not key:
        return out
    if key in plex:
        out.append((plex[key], 'Plex'))
    region = channel.get('_region', '')
    for cc in dict.fromkeys([ALTPLUTO_REGION.get(region), 'us']):
        if cc and key in pluto.get(cc, {}):
            out.append((pluto[cc][key], f'AltPluto {cc}'))
            break
    if key in roku:
        out.append((roku[key], 'Roku'))
    return out


# ── quality guard: never swap Samsung's picture for a softer one ─────────────
QUALITY_CACHE = os.path.join(OUTPUT_DIR, 'swap_quality.json')
QUALITY_TTL_H = 72          # re-measure a stream after this many hours
SAMSUNG_DEFAULT_H = 1080    # Samsung is FHD; assume 1080 when its playlist doesn't say
QUALITY_WORKERS = 8


def _top_height(url):
    """Tallest RESOLUTION listed in an HLS master playlist (follows redirects), or None."""
    try:
        r = requests.get(url, timeout=TIMEOUT, headers={'User-Agent': 'Mozilla/5.0'})
        if r.status_code != 200 or '#EXTM3U' not in r.text[:200]:
            return None
        hs = [int(h) for h in re.findall(r'RESOLUTION=\d+x(\d+)', r.text)]
        return max(hs) if hs else None
    except Exception:
        return None


def pick_swaps(data, channels, blocked, sources):
    """{channel_id: (url, label)} for swaps that are NOT a quality downgrade,
    and {channel_id: reason} for blocked channels that keep their Samsung link."""
    import time
    from concurrent.futures import ThreadPoolExecutor
    try:
        with open(QUALITY_CACHE, encoding='utf-8') as f:
            qc = json.load(f)
    except Exception:
        qc = {}
    now = time.time()
    cands = {cid: find_swaps(channels[cid], sources) for cid in blocked if cid in channels}
    cands = {cid: c for cid, c in cands.items() if c}

    def cache_key(kind, cid, label=''):
        return f"{kind}|{cid}|{label}"
    todo = {}
    for cid, lst in cands.items():
        todo[cache_key('orig', cid)] = PLAYBACK_URL.format(slug=data['slug'].format(id=cid))
        for url, label in lst:
            todo[cache_key('alt', cid, label)] = url
    todo = {k: u for k, u in todo.items()
            if k not in qc or now - qc[k].get('t', 0) > QUALITY_TTL_H * 3600}
    if todo:
        print(f"  measuring picture quality of {len(todo)} streams ...")
        with ThreadPoolExecutor(QUALITY_WORKERS) as pool:
            for k, h in zip(todo, pool.map(_top_height, todo.values())):
                qc[k] = {'h': h, 't': now}
    live = set()
    for cid, lst in cands.items():
        live.add(cache_key('orig', cid)); live.update(cache_key('alt', cid, l) for _, l in lst)
    qc = {k: v for k, v in qc.items() if k in live}
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    with open(QUALITY_CACHE, 'w', encoding='utf-8') as f:
        json.dump(qc, f, separators=(',', ':'))

    chosen, kept = {}, {}
    for cid in blocked:
        lst = cands.get(cid)
        if not lst:
            kept[cid] = 'no VPN-free copy'
            continue
        orig_h = (qc.get(cache_key('orig', cid)) or {}).get('h') or SAMSUNG_DEFAULT_H
        best_seen = None
        for url, label in lst:
            h = (qc.get(cache_key('alt', cid, label)) or {}).get('h')
            if h and h >= orig_h:
                chosen[cid] = (url, f'{label} {h}p')
                break
            if h and (best_seen is None or h > best_seen):
                best_seen = h
        else:
            kept[cid] = (f'VPN-free copy only {best_seen}p, Samsung {orig_h}p' if best_seen
                         else 'VPN-free copy, quality unknown')
    print(f"  quality guard: {len(chosen)} swaps kept, "
          f"{sum(1 for r in kept.values() if r != 'no VPN-free copy')} skipped as a downgrade/unknown")
    return chosen, kept


def generate_m3u_playlist(data, channels, blocked=frozenset(), choices=None, report=None, status=None):
    """Generate M3U playlist content"""
    lines = ['#EXTM3U']
    
    # Sort channels: by country first (REGION_ORDER), then chno or name within it
    def region_rank(ch):
        r = ch.get('_region', '')
        return (REGION_ORDER.index(r) if r in REGION_ORDER else len(REGION_ORDER), r)
    if SORT_BY == 'name':
        sorted_channels = sorted(channels.items(), key=lambda x: (region_rank(x[1]), x[1]['name'].strip().lower()))
    else:
        sorted_channels = sorted(channels.items(), key=lambda x: (region_rank(x[1]), x[1].get('chno', 999999)))
    
    current_chno = START_CHNO
    
    for channel_id, channel in sorted_channels:
        # Skip DRM channels if not including them
        if channel.get('license_url') and not INCLUDE_DRM:
            continue
        
        name = channel['name']
        logo = channel['logo']
        region = channel.get('_region', '')
        # Same country names as the old Google-Script playlist (Matt's own region names),
        # so TiviMate favourites / custom groups keep matching. Fallback: our table.
        country = (data.get('regions', {}).get(region, {}).get('name')
                   or REGION_NAMES.get(region, region.upper() or 'Other'))
        if GROUP_BY == 'genre':
            group = channel['group']
        elif GROUP_BY == 'country_genre':
            group = f"{country} | {channel['group']}"
        else:
            group = country
        group = group.replace('"', "'")
        url = PLAYBACK_URL.format(slug=data['slug'].format(id=channel_id))
        swapped, why = None, ''
        if choices and channel_id in blocked:
            chosen, kept = choices
            if channel_id in chosen:
                url, swapped = chosen[channel_id]
            else:
                why = kept.get(channel_id, '')
            if report is not None:
                report.append((channel.get('_region', ''), channel['name'], swapped or '-', why))

        if status is not None:
            status[channel_id] = (swapped, channel_id in blocked, why)

        # Add DRM indicator if applicable (a swapped-in copy is never DRM)
        drm = bool(channel.get('license_url')) and not swapped
        if drm and DRM_NAME_TAG:
            name = f"{name} [DRM]"
        
        # Use original channel number or sequential numbering
        if channel.get('chno') and START_CHNO == 1:
            chno = channel['chno']
        else:
            chno = current_chno
            current_chno += 1
        
        # Generate M3U entry
        extinf_line = f'#EXTINF:-1 tvg-id="{channel_id}" tvg-name="{name}" tvg-logo="{logo}" group-title="{group}" tvg-chno="{chno}"'
        
        # Add DRM attributes if applicable
        if drm:
            extinf_line += f' drm="true" license-url="{channel["license_url"]}"'
        
        extinf_line += f',{name}'
        
        lines.extend([extinf_line, url])
    
    return '\n'.join(lines)

# ── EPG house rules ──────────────────────────────────────────────────────────
# Matt's guide passes through untouched otherwise. Applied to every programme:
#  1. S/E written inside titles/sub-titles ("S09 E034", "S8:E2", "S03E153",
#     "(S3E2)", "Staffel 9 (2022) - S09 E034", ", Season 4, Episode 09, ...")
#     -> real <episode-num> (xmltv_ns + spaced onscreen "S09 E34"); the text
#     left over becomes the title / episode name.
#  2. Existing onscreen "S05E06" -> "S05 E06" + xmltv_ns.
#  3. Trailing part markers "(1)" -> ": Part 1" in the channel's language
#     (Teil / Partie / Parte / Part).
#  4. Sub-titles that only say "Episode 5" / "Folge 5" (when an S/E exists) or
#     just repeat the title are dropped.
#  5. "--": descriptions get " — " (titles and sub-titles a spaced hyphen " - ", and
#     "Name -- Part 2" -> "Name: Part 2"); unspaced word--word on German-language
#     channels (DE/AT/CH) is a compound typo -> "-"; ids/urls untouched.
#  7. Matt's guide has no sub-titles: "Show - Episode name" is split into title +
#     sub-title when "Show" starts 3+ titles on that channel ("Show: x" left alone).
#  8. "Show - Episode N" -> title Show + episode number (season if the show names it);
#     German "Staffel N" leaves the title (season-only number if no S/E).
#  9. BLOCK CAPITAL titles / sub-titles -> title case, acronyms kept (UK, NBA, 4K ...).
# 10. Descriptions: en dash -> spaced em dash (number ranges keep a hyphen);
#     "word—word" -> "word — word"; placeholders untouched.
#  6. Trailing / doubled spaces in titles and sub-titles cleaned.
# Season 0 gets no xmltv_ns; episode 0 is never shown.
import xml.etree.ElementTree as ET

TIDY_EPG = os.getenv('TIDY_EPG', 'true').lower() == 'true'

_SE_TOKEN = re.compile(
    r'\(?\bS(\d{1,2})\s*:?\s*E(\d{1,4})(?:\s*-\s*E?(\d{1,4}))?\b\)?', re.I)
_SE_WORDS = re.compile(
    r'\b(?:Season|Staffel|Saison|Temporada|Stagione)\s*(\d{1,2})\s*[,:\-–]?\s*'
    r'(?:Episode|Episodio|Épisode|Episódio|Folge|Aflevering)\s*(\d{1,4})'
    r'(?:\s*(?:et|und|and|&|y|e)\s*(\d{1,4}))?\b', re.I)
_SEASON_PREFIX = re.compile(
    r'^\s*(?:Season|Staffel|Saison|Temporada|Stagione)\s*\d{1,2}(?:\s*\(\d{4}\))?\s*[-–:,]?\s*', re.I)
_EP_ONLY = re.compile(
    r'^(?:Episode|Epiosde|Ep\.?|Episodio|Épisode|Episódio|Folge|Aflevering|Afl\.)\s*\d+$', re.I)
_SEP = ' \t-–—:,|'
_PART_WORD = {'DE': 'Teil', 'AT': 'Teil', 'CH': 'Teil', 'FR': 'Partie',
              'ES': 'Parte', 'IT': 'Parte'}
_PART_END = re.compile(r'\s*\((\d{1,2})\)$')
_ONSCREEN_OLD = re.compile(r'^S(\d+)E(\d+)$', re.I)


def _clean(s):
    s = re.sub(r'[  ]{2,}', ' ', s or '').strip()
    return s.strip(_SEP).strip()


_HYPHEN_LANG = {'DE', 'AT', 'CH'}     # German compounds: "Final--Rezepte" -> "Final-Rezepte"


def _dashes(s, cc='', text=False):
    """Descriptions (text=True): spaced "--" -> " — "; unspaced word--word -> " — ", or a single
    hyphen on German-language channels. Titles / sub-titles: "--" -> spaced hyphen " - ", and
    "Name -- Part 2" -> "Name: Part 2". Code-like strings (ids with "_" or "/") are left alone."""
    if not s or '--' not in s:
        return s
    dash = ' — ' if text else ' - '

    def unspaced(m):
        token = re.search(r'\S*$', s[:m.start()]).group(0) + '--' + re.match(r'\S*', s[m.end():]).group(0)
        if '_' in token or '/' in token or '=' in token:
            return m.group(0)                          # an id / url, not text
        return '-' if cc in _HYPHEN_LANG else dash
    if not text:
        s = re.sub(r'\s*-{2,}\s*(?=(?:Part|Teil|Partie|Parte)\s+\d)', ': ', s)
    s = re.sub(r'(?<=\w)-{2,}(?=\w)', unspaced, s)
    s = re.sub(r'(?<![\w_])\s*-{2,}\s*(?![\w_])|\s+-{2,}\s*|\s*-{2,}\s+', dash, s)
    return re.sub(r' {2,}', ' ', s)


# Descriptions: en dash -> spaced em dash (number ranges keep a hyphen); unspaced em dash -> spaced
_RANGE = re.compile(r'(?<=\d)\s*–\s*(?=\d)')


def _desc_dashes(s):
    """-> (text, 1 if the en dash rule changed it else 0, 1 if the em dash spacing changed it else 0)"""
    en = em = 0
    if '–' in s:
        s2 = re.sub(r'\s*–\s*', ' — ', _RANGE.sub('-', s))
        en, s = int(s2 != s), s2
    if re.search(r'\S—|—\S', s):
        s2 = re.sub(r'\s*—\s*', ' — ', s)
        em, s = int(s2 != s), s2
    return s, en, em


# ── Title case for block capitals ("TOP 10 CHART" -> "Top 10 Chart", "FOCUS UK" -> "Focus UK") ──
_KEEP_CAPS = set("""UK US USA TV MMA NBA NFL NHL MLB MLS UFC WWE AEW NXT DJ MTV BBC CNN ABC CBS NBC FOX HD UHD
4K 8K ESPN HBO AMC TBS TNT CNBC NHK KBS SBS MBC JTBC ARD ZDF RTL TF1 M6 BFM PSG FIFA UEFA NCAA PGA ATP WTA
WRC F1 F2 GP NASCAR PBR LIV DIY BBQ FBI CIA NYPD CSI LAPD NCIS ICU ER DNA UFO NCT BTS EXO ITZY
NATO NASA VIP MVP CEO DC RV ATV DVD CD LP PC AI VR ASMR OVNI WION TMNT WRAL KTLA WPIX WABC
ETV AP ADVT FIBA TNA ABP NYC BRK PKGS MUTV VOD AC/DC
II III IV V VI VII VIII IX X XI XII XIII XIV XV XVI XVII XVIII XIX XX XXI""".split())
_SMALL = set("""a an the and or but nor of in on at to for by with from vs vs. via as per
de du des la le les et à au aux un une en sur par pour avec dans ou
y e el los las del con por para di da dei della delle il lo gli
und der die das den dem im vom zum zur mit von
do dos das ao aos no na nos nas em um uma""".split())


def _cap_part(core, first):
    up = core.upper()
    if _keep_upper(core):
        return core
    if any(ch.isdigit() for ch in core):              # 2PM, 4K, T20 stay; 25TH -> 25th
        return core.lower() if re.fullmatch(r'\d+(?:ST|ND|RD|TH|ER|E|ÈME|EME)', up) else core
    if not first and core.lower() in _SMALL:
        return core.lower()
    if "'" in core:
        a, _, b = core.partition("'")
        if len(a) == 1 and a.upper() in 'LD' and len(b) > 2:          # L'AMOUR -> L'Amour
            return a.upper() + "'" + b[:1].upper() + b[1:].lower()
        return a[:1].upper() + a[1:].lower() + "'" + b.lower()         # C'EST -> C'est, DON'T -> Don't
    return core[:1].upper() + core[1:].lower()


def _cap_word(w, first):
    core = re.sub(r"^[^\wÀ-ÿ]+|[^\wÀ-ÿ'.]+$", '', w)
    if re.fullmatch(r"(?:[A-Za-z]\.){2,}[A-Za-z]?\.?", core):        # C.L.I.F., A.W.O.L., F.A.L.T.U
        return w
    core = core.rstrip('.')
    if not core:
        return w
    if _keep_upper(core):
        return w
    if '_' in core or re.search(r'[A-Za-zÀ-ÿ]-\d|\d-[A-Za-zÀ-ÿ]', core):  # 22_12-CRICKET-27, HITS-2, 6-TA
        return w
    parts = re.split(r'([+/-])', core)                                 # BRK+PKGS, K-POP, AC/DC
    new = ''.join(x if x in '+/-' or not x else _cap_part(x, first and n == 0)
                  for n, x in enumerate(parts))
    return w.replace(core, new, 1)


def _is_block_caps(s):
    cased = [c for c in s if c.isalpha() and (c.isupper() or c.islower())]
    if len(cased) < 4 or any(c.islower() for c in cased):
        return False
    if any(c.isalpha() and not (c.isupper() or c.islower()) for c in s):
        return False                                   # mixed with Korean / Arabic etc.: leave
    words = re.findall(r"[A-Za-zÀ-ÿ']+", s)
    return not all(w.upper() in _KEEP_CAPS for w in words)   # "WWE NXT" stays as is


_EN_REGIONS = {'US', 'CA', 'GB', 'IE', 'AU', 'NZ', 'IN', 'SG', 'PH'}        # title case; others untouched
# US call signs (KIRO, KOMO, WFAA ...): built each run from Matt's US channel names, and kept in
# capitals only on that station's own channel(s) - elsewhere "KUBO" / "KING" are just words
CALLSIGNS = {}            # call sign -> ids of the channels whose name carries it
CALLSIGNS_KEPT = {}       # call sign -> times it kept a title word in capitals (for the run log)
_CUR_CHANNEL = ['']       # channel of the programme being re-cased


def set_callsigns(data):
    CALLSIGNS.clear()
    for cid, c in data.get('regions', {}).get('us', {}).get('channels', {}).items():
        for t in re.findall(r'\b[KW][A-Z]{3}\b', c.get('name', '')):
            CALLSIGNS.setdefault(t, set()).add(cid)
    print(f"Call signs from US channel names: {len(CALLSIGNS)}")


def _keep_upper(core):
    """Acronyms, Roman numerals, no-vowel abbreviations and a station's own call sign stay in capitals."""
    up = core.upper()
    if up in _KEEP_CAPS or (up.endswith("'S") and up[:-2] in _KEEP_CAPS):
        return True
    if len(core) >= 2 and core.isalpha() and not re.search(r'[AEIOUYÀ-ÖØ-Ý]', up):
        return True                                    # BMX, DHB, WGN, PSST
    if _CUR_CHANNEL[0] in CALLSIGNS.get(up, ()):                         # KOMO on KOMO's channel
        CALLSIGNS_KEPT[up] = CALLSIGNS_KEPT.get(up, 0) + 1
        return True
    return False


def _title_case(s):
    out, first = [], True
    for tok in re.split(r'(\s+)', s):
        if not tok or tok.isspace():
            out.append(tok)
            continue
        out.append(_cap_word(tok, first))
        first = bool(re.search(r'[:\-–—|!?.]$', tok))
    return ''.join(out)


# ── "Show - Episode N", "Staffel N", "S8, Episode 5", "S01:05" ──
_EP_WORD = r'(?:Episode|Epiosde|Épisode|Episódio|Episodio|Folge|Ep\.?)'
_STAFFEL = re.compile(r'(?:\s*[-,|:]\s*|\s+I\s+|\s+)?\b(?:(\d{1,2})\.\s*Staffel|Staffel\s*(\d{1,2}))\b(?:\s*\(\d{4}\))?')
_S_COMMA_EP = re.compile(r'\bS(\d{1,2})\s*,\s*' + _EP_WORD + r'\s*(\d{1,4})\b', re.I)
_S_COLON = re.compile(r'\bS(\d{1,2})\s*:\s*(\d{1,3})\b')
_SEASON_TAIL = re.compile(r'^(.*?)\s*,?\s+(?:Season|Saison|Temporada|Stagione)\s+(\d{1,2})$', re.I)


def _strip_staffel(title):
    """-> (title without "Staffel N", season, "(2022)" or '') or None"""
    m = _STAFFEL.search(title)
    if not m:
        return None
    season = int(m.group(1) or m.group(2))
    year = re.search(r'\(\d{4}\)', m.group(0))
    year = year.group(0) if year else ''
    before = title[:m.start()].rstrip(' -,|:')
    after = title[m.end():].lstrip(' -,|:')
    if not before:
        return (after, season, year) if after else None
    return (f"{before} - {after}" if after else before), season, year


_EP_NODASH = re.compile(r'^(.*?\S)(?:[\s:,]+S(\d{1,2}))?[\s:,]+' + _EP_WORD + r'\s*(\d{1,5})$', re.I)
_AR_SE = re.compile(r'^(.*?\S)\s*-\s*م\s*([\d٠-٩]{1,3})\s*-\s*ح\s*([\d٠-٩]{1,4})\s*$')
# Arabic "الموسم 2: الحلقة 5" ("Season 2: Episode 5"), western or Arabic-Indic digits
_AR_SEASON_EP = re.compile(r'الموسم\s*([\d٠-٩]{1,3})\s*[:،,]?\s*الحلقة\s*([\d٠-٩]{1,4})')


# "Show: الحلقة 12" and "Pardo E72" -> episode-only number
_AR_EP_ONLY = re.compile(r'^(.*?\S)\s*[:،]\s*الحلقة\s*([\d٠-٩]{1,4})$')
_E_TAIL = re.compile(r'^(.*?\S)\s+E(\d{1,4})$')
_ROMAN_TAIL = re.compile(r'^(.*?\S)(?:\s*-\s*|\s+)([IVX]{1,5})$')
_ROMAN = {'I': 1, 'V': 5, 'X': 10}


def _roman(r):
    n = 0
    for a, b in zip(r, r[1:] + ' '):
        v = _ROMAN[a]
        n += -v if b != ' ' and _ROMAN[b] > v else v
    return n
# split guards: "19 - 2: ...", "112 - Feuerwache", "04 06 FB - ..." / sub-title only a time
_CODEISH = re.compile(r'^(?:[\d./:#-]+|[A-Z]{1,3})(?:\s+(?:[\d./:#-]+|[A-Z]{1,3}))*$')
_TIME_ONLY = re.compile(r'^\d{1,2}(?::\d{2})?\s*[ap]\.?\s*m\.?$|^\d{1,2}:\d{2}$', re.I)
_QUOTES = '"\'“”‘’«»„'


_QUOTE_PAIRS = {('"', '"'), ('“', '”'), ('„', '“'), ('‘', '’'), ("'", "'")}
# Don't / Truckin’: after a letter and before a letter (or ending the quoted text) = an apostrophe
_APOSTROPHE = re.compile(r"(?<=[^\W\d_])['’](?=[^\W\d_]|$)")


def _has_apostrophe(inner):
    return int(bool(_APOSTROPHE.search(inner)))


def _wrapped(sub):
    """One matching pair of quote marks round the whole sub-title, none inside
    (apostrophes between two letters don't count)."""
    if not sub or len(sub) < 3 or (sub[0], sub[-1]) not in _QUOTE_PAIRS:
        return False
    inner = _APOSTROPHE.sub('', sub[1:-1])
    return not any(q in inner for q in _QUOTES)


def _load_cut_titles():
    """36-character titles Matt cut off -> full title (checked once against TMDB; no lookups at run time)."""
    try:
        with open('cut_titles.json', encoding='utf-8') as f:
            return {k: v for k, v in json.load(f).items() if v}
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"cut_titles.json unreadable ({e}) - titles left as Matt has them")
        return {}


CUT_TITLES = _load_cut_titles()
_TITLE_FIXES = {'La compañera de cuerto perfecto': 'La compañera de cuarto perfecta'}
_BILINGUAL_CHANNELS = {'US19000247F'}       # Lifetime Cine Selecto: "English - Spanish" titles


_SEASON_QUOTED = re.compile(r'^(.*?\S)\s+(?:S(\d{1,2})|Season\s+(\d{1,2}))\s*-\s*(["“„‘\'].*\S)$', re.I)
_TITLE_SEASON = re.compile(r'^(.*?\S)[\s,:]+(?:S(\d{1,2})|Season\s+(\d{1,2}))$', re.I)
_SUB_EP_PREFIX = re.compile(r'^(?:Ep\.?|Episode|Epiosde)\s*(\d{1,4})(?:\s*-\s*(.*))?$', re.I)
_YEAR_SEASON = re.compile(r'\bS((?:19|20)\d\d)(?:\s*E\d{1,4})?\b')


def _get_se(prog):
    on = next((e.text or '' for e in prog.findall('episode-num') if e.get('system') == 'onscreen'), '')
    m = re.fullmatch(r'(?:S(\d+))?\s*(?:E(\d+))?(?:-\d+)?', on.strip())
    if not on.strip() or not m:
        return None
    return (int(m.group(1)) if m.group(1) else None, int(m.group(2)) if m.group(2) else None)


def _final_se(prog, title, sub, stats):
    """S/E clean-up on the final titles / sub-titles (after the split)."""
    se = _get_se(prog)
    new = se
    # sub-title "Season 3, Episode 6" / "S01E05 Name"
    hit = _find_se(sub) if sub else None
    if hit and hit[1] > 0:
        new = new or (hit[0], hit[1])
        sub = _clean(hit[4]) or _clean(_SEASON_PREFIX.sub('', hit[3]))
        stats['sub_se'] += 1
    # sub-title only "Episode 5" / "Episódio 5" / "Amor de Aluguel: Episódio 5"
    if sub:
        m = re.fullmatch(r'(?:(.*?)[\s:]+)?' + _EP_WORD + r'\s*(\d{1,5})', sub, re.I)
        if m and (not m.group(1) or m.group(1).lower() == (title or '').lower()) and int(m.group(2)) > 0:
            if not new or new[1] is None:
                new = ((new[0] if new else None), int(m.group(2)))
            sub = ''
            stats['sub_ep_only'] += 1
    # season marker left at the end of the title: "Show S1", "Show Season 01"
    m = _TITLE_SEASON.match(title or '')
    if m and not _YEAR_SEASON.search(title):
        season = int(m.group(2) or m.group(3))
        title = _clean(m.group(1))
        stats['title_season_marker'] += 1
        if season == 0:                                            # "Franco S0": no season 0 number
            pass
        elif not new:
            new = (season, None)
        elif new[0] is None:
            new = (season, new[1])
        e = _SUB_EP_PREFIX.match(sub or '')                        # "Ep 7 - Pop's New Pal"
        if e and new and int(e.group(1)) > 0 and (new[1] is None or new[1] == int(e.group(1))):
            new, sub = (new[0], int(e.group(1))), _clean(e.group(2) or '')
            stats['sub_ep_prefix'] += 1
    # sub-title that only repeats the season ("S8")
    m = re.fullmatch(r'(?:S|Season\s*)(\d{1,2})', sub or '', re.I)
    if m and new and new[0] == int(m.group(1)):
        sub = ''
        stats['sub_season_dropped'] += 1
    elif m and new and new[1] is not None:                   # "Mudù - S7 - S8 E01": keep S08 E01
        sub = ''
        stats['stray_season_dropped'] += 1
    # year used as season ("S2025 E09"): no S/E; "(2025)" only when the description has the year
    y = _YEAR_SEASON.search(title or '') or _YEAR_SEASON.search(sub or '')
    if y or (new and new[0] and new[0] >= 1900):
        year = y.group(1) if y else str(new[0])
        title, sub = _clean(_YEAR_SEASON.sub('', title or '')), _clean(_YEAR_SEASON.sub('', sub or ''))
        new = None
        for old in prog.findall('episode-num'):
            prog.remove(old)
        stats['year_season'] += 1
        desc = prog.findtext('desc') or ''
        if year in desc and year not in title and year not in sub:
            sub = f"{sub} ({year})" if sub else f"({year})"
            stats['year_sub'] += 1
    if new and new != se and (new[0] is not None or new[1] is not None) and (new[1] is None or new[1] > 0):
        _add_epnum(prog, new[0], new[1], None)
    return title, sub


def _code_or_date(show):
    return show[:1].isdigit() and bool(_CODEISH.match(show))     # "GSG 9" is a name, not a code


def _ar_int(d):
    return int(d.translate(str.maketrans('٠١٢٣٤٥٦٧٨٩', '0123456789')))


def _show_episode_nodash(title):
    """"Show Ep.12", "Show Ep. 12", "Show Episode 12", "Show: Episode 12", "Show S1 EP5"
    -> (show, season or None, episode) or None. Bare "Episode 5" (no show) is left alone."""
    if ' - ' in title:
        return None
    m = _EP_NODASH.match(title)
    if not m:
        return None
    show, season = m.group(1).strip(' :,|-'), (int(m.group(2)) if m.group(2) else None)
    if not show or re.fullmatch(_EP_WORD, show, re.I):
        return None
    t = _SEASON_TAIL.match(show)
    if t and season is None:
        show, season = t.group(1).strip(' ,-:|'), int(t.group(2))
    return show, season, int(m.group(3))


def _show_episode(title):
    """"Show - Episode 12", "Show - Show Episode 12", "Show Season 1 - Show: Episode 7"
    -> (show, season or None, episode) or None"""
    if ' - ' not in title:
        return None
    show, ep_part = title.rsplit(' - ', 1)
    show = show.strip()
    m = re.fullmatch(r'(.*?)[\s:]*' + _EP_WORD + r'\s*(\d{1,5})', ep_part.strip(), re.I)
    if not m or not show:
        return None
    season, base = None, show
    t = _SEASON_TAIL.match(show)
    if t:
        base, season = t.group(1).strip(' ,-:|'), int(t.group(2))
    lead = m.group(1).strip(' :-')
    if lead and lead.lower() not in (show.lower(), base.lower()):
        return None                                    # "X - Other Name: Folge 3": not this rule
    parts = base.split(' - ')                          # "Sweet Dreams - Sweet Dreams - Episode 8"
    if len(parts) == 2 and parts[0].strip().lower() == parts[1].strip().lower():
        base = parts[0].strip()
    return base, season, int(m.group(2))


def _find_se(text):
    """(season, ep, ep_end, text-with-S/E-removed) or None."""
    for rx in (_SE_TOKEN, _SE_WORDS):
        m = rx.search(text or '')
        if m:
            s, e = int(m.group(1)), int(m.group(2))
            e2 = int(m.group(3)) if m.group(3) else None
            before, after = text[:m.start()], text[m.end():]
            return s, e, e2, before, after
    return None


def _set_text(prog, tag, value, after_tag):
    el = prog.find(tag)
    if value:
        if el is None:
            el = ET.Element(tag)
            anchor = prog.find(after_tag)
            idx = list(prog).index(anchor) + 1 if anchor is not None else 0
            prog.insert(idx, el)
        el.text = value
    elif el is not None:
        prog.remove(el)


def _add_epnum(prog, s, e, e2):
    """s None = episode only (onscreen "E1556", xmltv_ns ".1555."); e None = season only
    (onscreen "S26", xmltv_ns "25.."). Season 0 gets no xmltv_ns."""
    for old in prog.findall('episode-num'):
        prog.remove(old)
    if s is None:
        ns, on = f".{e - 1}.", f"E{e:02d}"
    elif e is None:
        ns, on = (f"{s - 1}.." if s > 0 else None), f"S{s:02d}"
    else:
        ns = f"{s - 1}.{e - 1}." if s > 0 else None
        on = f"S{s:02d} E{e:02d}" + (f"-{e2:02d}" if e2 else '')
    nums = []
    if ns:
        el = ET.Element('episode-num', system='xmltv_ns')
        el.text = ns
        nums.append(el)
    el = ET.Element('episode-num', system='onscreen')
    el.text = on
    nums.append(el)
    rating = prog.find('rating')
    idx = list(prog).index(rating) if rating is not None else len(prog)
    for n in reversed(nums):
        prog.insert(idx, n)


_PLACEHOLDER = 'Program information is not yet available'


def tidy_epg(epg_bytes):
    root = ET.fromstring(epg_bytes)
    CALLSIGNS_KEPT.clear()
    caps_left = {}
    stats = dict(se=0, respaced=0, parts=0, subs_dropped=0, dashes=0,
                 se_left=0, staffel=0, staffel_season_only=0, ep_n=0, ep_n_season=0,
                 caps_title=0, caps_sub=0, title_dashes=0, desc_en_dash=0, desc_em_spaced=0,
                 split=0, split_skipped_has_sub=0, title_em_dashes=0, arabic_se=0, ep_n_nodash=0,
                 arabic_season_ep=0, split_skipped_bracket=0, split_skipped_pipe=0,
                 split_skipped_code=0, split_skipped_time=0, split_quotes=0, post_split_se=0,
                 sub_prefix_dropped=0, staffel_year_sub=0, ar_ep_only=0, e_tail=0,
                 desc_dash_pairs=0, desc_trailing_dash=0, fffd_removed=0, ar_roman_season=0,
                 split_skipped_number=0, title_season_marker=0, sub_ep_prefix=0, sub_se=0,
                 sub_ep_only=0, sub_season_dropped=0, year_season=0, year_sub=0,
                 season_quoted=0, sub_repeat_number=0, stray_season_dropped=0, quotes_apostrophe=0,
                 title_typos=0, bilingual_titles=0, title_year_from_desc=0, cut_titles_completed=0)

    work = []      # (prog, title element) for the show/episode split pass
    for prog in root.iter('programme'):
        cc = (prog.get('channel') or '')[:2].upper()
        t_el = prog.find('title')
        title = _clean(t_el.text if t_el is not None else '')
        sub = _clean(prog.findtext('sub-title') or '')
        se = None

        # existing onscreen "S05E06"
        for en in prog.findall('episode-num'):
            m = _ONSCREEN_OLD.match((en.text or '').strip())
            if en.get('system') == 'onscreen' and m:
                se = (int(m.group(1)), int(m.group(2)), None)
                stats['respaced'] += 1

        # house rule 5 first: "--" in titles / sub-titles -> " - " (" -- Part 2" -> ": Part 2"),
        # and Matt's own em dashes there -> " - " too (only descriptions keep " — ")
        if '--' in title or '--' in sub:
            stats['title_dashes'] += 1
            title, sub = _clean(_dashes(title, cc)), _clean(_dashes(sub, cc))
        if '—' in title or '—' in sub:
            stats['title_em_dashes'] += 1
            title = _clean(re.sub(r'\s*—\s*', ' - ', title))
            sub = _clean(re.sub(r'\s*—\s*', ' - ', sub))

        # Matt cuts some titles at 36 characters: the ones completed once from TMDB (cut_titles.json)
        if title in CUT_TITLES:
            title = CUT_TITLES[title]
            stats['cut_titles_completed'] += 1

        # Matt's typos in titles
        if title in _TITLE_FIXES:
            title = _TITLE_FIXES[title]
            stats['title_typos'] += 1

        # Lifetime Cine Selecto: "English - Spanish" is one title, "English (Spanish)" - never split
        if prog.get('channel') in _BILINGUAL_CHANNELS and title.count(' - ') == 1 and not sub:
            en, es = (x.strip() for x in title.split(' - '))
            if en and es:
                title = f"{en} ({es})"
                stats['bilingual_titles'] += 1

        # Arabic "Title - م01 - ح5" (م = season, ح = episode)
        m = _AR_SE.match(title)
        if m and _ar_int(m.group(3)) > 0:
            title = _clean(m.group(1))
            se = se or (_ar_int(m.group(2)), _ar_int(m.group(3)), None)
            stats['arabic_se'] += 1
        m = _AR_SEASON_EP.search(title)
        if m and _ar_int(m.group(2)) > 0:
            before, after = _clean(title[:m.start()]), _clean(title[m.end():])
            if before or after:
                se = se or (_ar_int(m.group(1)), _ar_int(m.group(2)), None)
                title = before or after
                if before and after and not sub:
                    sub = after
                stats['arabic_season_ep'] += 1

        # house rule 3: S/E left in titles - "S01:05", "S8, Episode 5" (before the generic finder)
        for rx in (_S_COLON, _S_COMMA_EP):
            m = rx.search(title)
            if m and int(m.group(2)) > 0:
                before, after = _clean(title[:m.start()]), _clean(title[m.end():])
                if before:
                    se = se or (int(m.group(1)), int(m.group(2)), None)
                    title = before
                    if after and not sub:
                        sub = after
                    stats['se_left'] += 1
                    break

        # S/E inside the sub-title, then the title
        hit = _find_se(sub)
        if hit:
            s, e, e2, before, after = hit
            se = se or (s, e, e2)
            before = _SEASON_PREFIX.sub('', before)
            # both sides left ("Liebe für immer?, Season 4, Episode 11, Drei sind eine zu viel"):
            # the part after the S/E is the episode name
            sub = _clean(after) or _clean(before)
        else:
            hit = _find_se(title)
            if hit:
                s, e, e2, before, after = hit
                se = se or (s, e, e2)
                before, after = _clean(_SEASON_PREFIX.sub('', before)), _clean(after)
                if before[-1:] in _QUOTES and after[:1] in _QUOTES:     # Top Gear UK - "Season 3, Episode 6"
                    before, after = _clean(before[:-1]), _clean(after[1:])
                if before:
                    title = before
                    if after and not sub:
                        sub = after
                elif after:
                    title = after

        if se and (hit or prog.find('episode-num') is not None):
            if se[1] > 0:
                stats['se'] += 1 if hit else 0
            else:
                se = None

        # 'Show S1 - "Name"' -> title Show, sub-title Name, season-only number
        m = _SEASON_QUOTED.match(title)
        if m and not sub:
            title, sub = _clean(m.group(1)), m.group(4)
            if _wrapped(sub):
                stats['quotes_apostrophe'] += _has_apostrophe(sub[1:-1])
                sub = sub[1:-1].strip()                       # one clean pair: strip; else leave as is
            season = int(m.group(2) or m.group(3))
            if not se and season > 0:
                se = (season, None, None)
            stats['season_quoted'] += 1

        # house rule 3: German "Staffel N" out of the title; season-only number if no S/E
        st = _strip_staffel(title)
        if st:
            title, season, year = _clean(st[0]), st[1], st[2]
            stats['staffel'] += 1
            if not se and season > 0:
                se = (season, None, None)
            if year and not sub and ' - ' not in title:          # "Bares für Rares", "(2022)"
                sub = year
                stats['staffel_year_sub'] += 1

        # "Show: الحلقة 12" / "Pardo E72" -> title + episode-only number
        for rx, key in ((_AR_EP_ONLY, 'ar_ep_only'), (_E_TAIL, 'e_tail')):
            m = rx.match(title)
            if (m and _ar_int(m.group(2)) > 0 and not re.search(r'\bS\d{1,2}$', m.group(1))
                    and not re.fullmatch(r'[TS]\d{1,4}', m.group(1).strip())):   # "T3 E13": no show name
                title = _clean(m.group(1))
                season = se[0] if se else None
                r = _ROMAN_TAIL.match(title) if key == 'ar_ep_only' else None
                if r and _roman(r.group(2)) > 0:                    # "خاتون - II: الحلقة 21"
                    title, season = _clean(r.group(1)), _roman(r.group(2))
                    stats['ar_roman_season'] += 1
                if not se or se[1] is None:
                    se = (season, _ar_int(m.group(2)), None)
                stats[key] += 1
                break

        # house rule 2: "Show - Episode N" (and "Show Ep.N" with no dash) -> title Show,
        # episode number, no sub-title
        ep = _show_episode(title)
        if not ep:
            ep = _show_episode_nodash(title)
            if ep and ep[2] > 0:
                stats['ep_n_nodash'] += 1
        if ep:
            show, season, n = ep
            if n > 0:
                title = show
                stats['ep_n'] += 1
                if not se or se[1] is None:
                    season = season or (se[0] if se else None)
                    se = (season, n, None)
                    stats['ep_n_season'] += season is not None
                if sub and _EP_ONLY.match(sub):
                    sub = ''

        # part markers "(1)" at the end
        word = _PART_WORD.get(cc, 'Part')
        for name in ('title', 'sub'):
            val = title if name == 'title' else sub
            m = _PART_END.search(val)
            if m and not re.search(r'\(\d{4}\)$', val):
                val = f"{val[:m.start()].rstrip(' :-–')}: {word} {int(m.group(1))}"
                stats['parts'] += 1
                if name == 'title':
                    title = val
                else:
                    sub = val

        # 'Show S1 - "Episode 3"': the season came from the title, the episode from the sub-title
        if sub and se and se[1] is None and _EP_ONLY.match(sub) and int(re.search(r'\d+', sub).group(0)) > 0:
            se = (se[0], int(re.search(r'\d+', sub).group(0)), None)
            sub = ''
        # redundant sub-titles
        if sub and ((se and _EP_ONLY.match(sub)) or sub.lower() == title.lower()):
            sub = ''
            stats['subs_dropped'] += 1

        # descriptions: "--" -> " — " (house rule 6: en dash -> " — ", "word—word" -> "word — word")
        d_el = prog.find('desc')
        if d_el is not None and d_el.text and _PLACEHOLDER not in d_el.text:
            text = d_el.text
            if '--' in text:
                text = _dashes(text, cc, text=True)
                stats['dashes'] += 1
            t2 = re.sub(r'\s*-\s*[–—]\s*|\s*[–—]\s*-\s*', ' — ', text)   # "-–" / "- —" -> " — "
            stats['desc_dash_pairs'] += t2 != text
            text, en, em = _desc_dashes(t2)
            t2 = re.sub(r'\s*—\s*$', '', text)                         # no trailing " — "
            stats['desc_trailing_dash'] += t2 != text
            text = t2
            stats['desc_en_dash'] += en
            stats['desc_em_spaced'] += em
            d_el.text = text

        if t_el is not None:
            t_el.text = title
        _set_text(prog, 'sub-title', sub, 'title')
        if se and (se[1] is None or se[1] > 0):
            _add_epnum(prog, *se)
            stats['staffel_season_only'] += se[1] is None
        else:
            for old in prog.findall('episode-num'):
                prog.remove(old)
        work.append((prog, t_el, cc))

    # house rule 1: "Show - Episode name" -> title + sub-title, only when that "Show" prefix
    # appears 3+ times on the same channel ("Show: Episode" with a colon is left alone)
    prefix = {}
    for prog, t_el, cc in work:
        if t_el is not None and t_el.text and ' - ' in t_el.text:
            key = (prog.get('channel'), t_el.text.split(' - ', 1)[0])
            prefix[key] = prefix.get(key, 0) + 1
    for prog, t_el, cc in work:
        if t_el is None or not t_el.text or ' - ' not in t_el.text:
            continue
        show, rest = (x.strip() for x in t_el.text.split(' - ', 1))
        if prefix.get((prog.get('channel'), show), 0) < 3 or not show or not rest:
            continue
        if t_el.text.startswith(('[', '【')):           # Korean bracket titles: leave as they are
            stats['split_skipped_bracket'] += 1
            continue
        if ' | ' in t_el.text:
            stats['split_skipped_pipe'] += 1
            continue
        if _code_or_date(show):                         # "19 - 2: ...", "112 - Feuerwache ..."
            stats['split_skipped_code'] += 1
            continue
        if _TIME_ONLY.match(rest):                      # "Show - 7 AM"
            stats['split_skipped_time'] += 1
            continue
        if re.fullmatch(r'\d+', rest):                  # "Letterman - 1", "NHL 2026 - 27"
            stats['split_skipped_number'] += 1
            continue
        if prog.find('sub-title') is not None:
            stats['split_skipped_has_sub'] += 1
            continue
        title, sub = show, ('' if rest.lower() == show.lower() else rest)
        stats['split'] += 1

        # the S/E rules again on the split result ("Wild Fed S1 EP3 - x" -> "Wild Fed", S01 E03)
        has_se = any(e.get('system') == 'onscreen' for e in prog.findall('episode-num'))
        se, hit = None, None
        for rx in (_S_COLON, _S_COMMA_EP):
            m = rx.search(title)
            if m and int(m.group(2)) > 0 and _clean(title[:m.start()]):
                se, title = (int(m.group(1)), int(m.group(2)), None), _clean(title[:m.start()])
                break
        if not se:
            hit = _find_se(title)
            if hit and hit[1] > 0 and _clean(_SEASON_PREFIX.sub('', hit[3])):
                se, title = hit[:3], _clean(_SEASON_PREFIX.sub('', hit[3]))
        if not se:
            ep = _show_episode_nodash(title)
            if not ep:
                m = _E_TAIL.match(title) or _AR_EP_ONLY.match(title)
                ep = (_clean(m.group(1)), None, _ar_int(m.group(2))) if m else None
                if ep and re.fullmatch(r'[TS]\d{1,4}', ep[0]):     # "T3 E13": no show name left
                    ep = None
            if ep and ep[2] > 0:
                se, title = (ep[1], ep[2], None), ep[0]
        if sub and not se:
            m = re.fullmatch(r'(?:(.*?)[\s:]+)?' + _EP_WORD + r'\s*(\d{1,5})', sub, re.I)
            if m and (not m.group(1) or m.group(1).lower() == title.lower()) and int(m.group(2)) > 0:
                se, sub = (None, int(m.group(2)), None), ''
        if se:
            stats['post_split_se'] += 1
            if not has_se:
                _add_epnum(prog, *se)
        t_el.text = title
        _set_text(prog, 'sub-title', sub, 'title')

    # house rule 4 last, on the final titles and sub-titles: block capitals -> title case on
    # English-language regions; every other language is left as it is (counted for the log).
    # A sub-title starting "<title> - " loses that prefix.
    def scrub(text):                     # U+FFFD crashes IPTVBoss: drop it (and one space before it)
        if text and '\ufffd' in text:
            stats['fffd_removed'] += text.count('\ufffd')
            text = re.sub(' ?\ufffd', '', text)
        return text

    for prog, t_el, cc in work:
        title = scrub(t_el.text if t_el is not None else '')
        st_el = prog.find('sub-title')
        sub = scrub(st_el.text if st_el is not None else '')
        d_el = prog.find('desc')
        if d_el is not None and d_el.text and '\ufffd' in d_el.text:
            d_el.text = scrub(d_el.text)
        if title and sub and sub.lower().startswith(title.lower() + ' - '):
            sub = sub[len(title) + 3:].strip()
            stats['sub_prefix_dropped'] += 1
            if re.fullmatch(r'\d{1,5}', sub) and int(sub) > 0:  # "Live PD - Live PD - 294" -> E294
                if _get_se(prog) is None:
                    _add_epnum(prog, None, int(sub), None)
                sub = ''
                stats['sub_repeat_number'] += 1
        if _wrapped(sub):                                    # one pair round the whole sub-title
            stats['quotes_apostrophe'] += _has_apostrophe(sub[1:-1])
            sub = sub[1:-1].strip()
            stats['split_quotes'] += 1
        title, sub = _final_se(prog, title, sub, stats)
        if sub and title and sub.lower() == title.lower():          # "Franco S1" / "Franco"
            sub = ''
            stats['subs_dropped'] += 1
        _CUR_CHANNEL[0] = prog.get('channel') or ''
        for name in ('title', 'sub'):
            val = title if name == 'title' else sub
            if not val or not _is_block_caps(val):
                continue
            if cc not in _EN_REGIONS:
                caps_left[cc] = caps_left.get(cc, 0) + 1
                continue
            stats['caps_' + name] += 1
            if name == 'title':
                title = _title_case(val)
            else:
                sub = _title_case(val)
        # a film: no S/E, no sub-title, no year in the title, description ends "(2021)" -> title year
        if title and not sub and prog.find('episode-num') is None and not re.search(r'\b(?:19|20)\d\d\b', title):
            m = re.search(r'\(((?:19|20)\d\d)\)\s*$', prog.findtext('desc') or '')
            if m:
                title = f"{title} ({m.group(1)})"
                stats['title_year_from_desc'] += 1
        if t_el is not None:
            t_el.text = title
        _set_text(prog, 'sub-title', sub, 'title')

    print("  EPG tidy: " + ", ".join(f"{k} {v}" for k, v in stats.items()))
    if CALLSIGNS_KEPT:
        print("  EPG tidy: call signs kept in capitals: "
              + ", ".join(f"{k} {v}" for k, v in sorted(CALLSIGNS_KEPT.items(), key=lambda x: -x[1])))
    if caps_left:
        print("  EPG tidy: block capitals left as they are (other languages): "
              + ", ".join(f"{k} {v}" for k, v in sorted(caps_left.items(), key=lambda x: -x[1])))
    return ET.tostring(root, encoding='utf-8', xml_declaration=True)


def add_guide_icons(epg_bytes, logos):
    """Give the guide's <channel> entries the local logos (only where the channel has no icon).
    Runs every time, whether or not the tidy step ran."""
    if not logos:
        return epg_bytes
    added = 0

    def fix(m):
        nonlocal added
        block, cid = m.group(0), m.group(1).decode()
        url = logos.get(cid)
        if not url or re.search(rb'<icon\b[^>]*src="[^"]+"', block):
            return block
        added += 1
        icon = ('<icon src="%s" />' % html.escape(url, quote=True)).encode()
        if block.endswith(b'/>'):                      # <channel id="X" />
            return block[:-2].rstrip() + b'>' + icon + b'</channel>'
        return block.replace(b'</channel>', icon + b'</channel>', 1)
    ids = b'|'.join(re.escape(k.encode()) for k in logos)
    out = re.sub(rb'<channel id="(' + ids + rb')"\s*(?:/>|>.*?</channel>)', fix, epg_bytes, flags=re.S)
    print(f"Guide icons: {added} channels got a local logo")
    return out


def save_files(playlist_content, epg_content):
    """Save M3U and EPG files to output directory"""
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    
    # Save M3U playlist
    playlist_path = os.path.join(OUTPUT_DIR, PLAYLIST_FILE)
    with open(playlist_path, 'w', encoding='utf-8') as f:
        f.write(playlist_content)
    print(f"Saved playlist: {playlist_path}")
    
    # Save EPG XML, gzipped (mtime=0 keeps the bytes identical when the guide hasn't changed)
    epg_path = os.path.join(OUTPUT_DIR, EPG_FILE)
    with open(epg_path, 'wb') as raw, gzip.GzipFile(filename='samsung_tvplus.xml', mode='wb',
                                                    fileobj=raw, mtime=0, compresslevel=9) as f:
        f.write(epg_content)
    print(f"Saved EPG: {epg_path} ({os.path.getsize(epg_path) / 1e6:.1f} MB gzipped, "
          f"{len(epg_content) / 1e6:.1f} MB plain)")
    # The old plain guide would otherwise be carried along by the workflow's copy of output/
    old_plain = os.path.join(OUTPUT_DIR, 'samsung_tvplus.xml')
    if os.path.exists(old_plain):
        os.remove(old_plain)
        print(f"Removed old plain guide: {old_plain}")
    
    return playlist_path, epg_path

def _host_family(host):
    for key, label in (('samsungtv.plus', 'Samsung'), ('amagi', 'Amagi'), ('pluto', 'Pluto'),
                       ('wurl', 'Wurl'), ('cloudfront', 'CloudFront'), ('akamai', 'Akamai'),
                       ('rakuten', 'Rakuten'), ('its-newid', 'NEW ID'), ('stingray', 'Stingray')):
        if key in (host or ''):
            return label
    return host or '?'


def write_status(channels, status, report=None):
    from status_page import update_status, epg_stats
    regions = {}
    for cid, ch in channels.items():
        swapped, is_blocked, why = status.get(cid, (None, False, ''))
        code, host = CENSUS.get(cid, (None, None))
        if swapped:
            st, detail = 'free', f'swapped · {swapped}'
        elif code == '200':
            st, detail = 'free', 'plays abroad'
        elif code is not None:
            st = 'blocked'
            detail = f'{_host_family(host)} · {"no answer" if code == "000" else code}'
            if why and why != 'no VPN-free copy':
                detail += f' · {why}'
        else:
            st, detail = 'unknown', 'not in census yet'
        if ch.get('license_url') and not swapped:
            detail += ' · DRM'
        r = ch.get('_region', '')
        regions.setdefault(r, {'name': REGION_NAMES.get(r, r.upper()), 'channels': []})['channels'].append(
            {'id': cid, 'name': ch['name'], 'logo': ch.get('logo', ''), 'group': ch.get('group', ''),
             'status': st, 'detail': detail})
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    now = datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')
    notes = []
    if CENSUS:
        notes.append(f"Geo census: {sum(1 for c, _ in CENSUS.values() if c == '200')} of {len(CENSUS)} "
                     "channels play from abroad as-is")
    else:
        notes.append(f"No {GEO_CENSUS} yet - every channel shows as unknown")
    if report:
        sw = sum(1 for r in report if r[2] != '-')
        kept = sum(1 for r in report if r[2] == '-' and r[3].startswith('VPN-free copy'))
        notes.append(f"{sw} blocked channels swapped to a VPN-free copy; "
                     f"{kept} kept on Samsung FHD instead of a softer copy")
    health = {
        'repo': 's-digweed/SamsungTVPlus', 'every_h': 1,
        'm3u_updated': now,
        'epg_updated': now,
        'notes': notes,
    }
    health.update(epg_stats(os.path.join(OUTPUT_DIR, EPG_FILE)))
    update_status('Samsung TV Plus', regions,
                  os.path.join(OUTPUT_DIR, 'status.json'), os.path.join(OUTPUT_DIR, 'status_state.json'),
                  health=health)


def write_swap_report(report, total):
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    swapped = [r for r in report if r[2] != '-']
    from collections import Counter
    by_src = Counter(r[2].split()[0] for r in swapped)
    lines = [f"Samsung TV Plus VPN-free swaps ({datetime.utcnow():%Y-%m-%d %H:%M} UTC)",
             f"Channels: {total}   geo-blocked (per {GEO_CENSUS}): {len(report)}   "
             f"swapped to a VPN-free copy: {len(swapped)}   still need VPN: {len(report) - len(swapped)} "
             f"({sum(1 for r in report if r[2] == '-' and r[3].startswith('VPN-free copy'))} of them kept at "
             f"Samsung quality instead of a softer copy)",
             "By source: " + ", ".join(f"{k} {v}" for k, v in by_src.most_common()), ""]
    for region in REGION_ORDER + sorted({r[0] for r in report} - set(REGION_ORDER)):
        rows = [r for r in report if r[0] == region]
        if not rows:
            continue
        lines.append(f"[{REGION_NAMES.get(region, region.upper())}]  swapped {sum(1 for r in rows if r[2] != '-')}/{len(rows)}")
        lines += [f"  {'+' if src != '-' else ' '} {name}  ({src if src != '-' else (why or '-')})"
                  for _, name, src, why in sorted(rows, key=lambda r: (r[2] == '-', r[1].lower()))]
        lines.append("")
    with open(os.path.join(OUTPUT_DIR, SWAP_REPORT), 'w', encoding='utf-8') as f:
        f.write("\n".join(lines) + "\n")
    print(lines[1]); print(lines[2])


def main():
    """Main execution function"""
    print("Samsung TV Plus M3U/EPG Generator for TiviMate")
    print("=" * 50)
    
    try:
        # Parse configuration
        regions = [r.strip() for r in DEFAULT_REGIONS.split(',') if r.strip()]
        groups = [g.strip() for g in DEFAULT_GROUPS.split(',') if g.strip()] if DEFAULT_GROUPS else []
        
        print(f"Regions: {regions}")
        print(f"Groups: {groups if groups else 'All'}")
        print(f"Include DRM: {INCLUDE_DRM}")
        print(f"Sort by: {SORT_BY}")
        print()
        
        # Get channel data
        data = get_channel_data()
        print(f"Downloaded channel data with {len(data.get('regions', {}))} regions")
        
        # Filter channels
        channels = filter_channels(data, regions, groups)
        print(f"Filtered to {len(channels)} channels")
        local_logos = apply_local_logos(channels, load_local_logos())
        set_callsigns(data)
        
        # VPN-free swaps for channels geo-blocked outside their country
        blocked, sources, report = set(), None, []
        if VPN_FREE_SWAPS:
            blocked = load_geo_blocked()
            if blocked:
                sources = load_swap_sources()

        # Generate M3U playlist
        choices = pick_swaps(data, channels, blocked, sources) if sources else None
        status = {}
        playlist_content = generate_m3u_playlist(data, channels, blocked, choices, report, status)
        if sources:
            write_swap_report(report, len(channels))
        
        # Get EPG data (use first region or 'all')
        epg_region = regions[0] if len(regions) == 1 and regions[0] != 'all' else 'all'
        epg_content = get_epg_data(epg_region)
        print(f"Downloaded EPG data for region: {epg_region}")
        if TIDY_EPG:
            try:
                epg_content = tidy_epg(epg_content)
            except Exception as e:
                print(f"EPG tidy failed ({e}) - using Matt's guide as-is")
        epg_content = add_guide_icons(epg_content, local_logos)
        
        # Save files
        playlist_path, epg_path = save_files(playlist_content, epg_content)
        
        # Status page data (output/status.json for status.html)
        try:
            write_status(channels, status, report)
        except Exception as e:
            print(f"Status page step failed ({e}) - continuing")

        print("\nGeneration completed successfully!")
        print(f"Files saved in '{OUTPUT_DIR}' directory")
        
        # Print statistics
        playlist_lines = playlist_content.count('\n')
        channel_count = playlist_content.count('#EXTINF')
        drm_count = playlist_content.count('[DRM]')
        
        print(f"\nStatistics:")
        print(f"- Total channels: {channel_count}")
        print(f"- DRM channels: {drm_count}")
        print(f"- Playlist lines: {playlist_lines}")
        print(f"- EPG size: {len(epg_content):,} bytes")
        
    except Exception as e:
        print(f"Error: {e}")
        raise

if __name__ == '__main__':
    main()
