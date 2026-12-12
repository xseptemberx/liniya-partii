#!/usr/bin/env python3
"""Публикация выпуска подкаста «Линия партии».

    python3 publish.py ПАПКА_ВЫПУСКА            # опубликовать выпуск
    python3 publish.py ПАПКА_ВЫПУСКА --dry-run  # собрать всё локально, ничего не выкладывать
    python3 publish.py --rebuild                # пересобрать ленту и страницу из docs/episodes.json

В папке выпуска: один .mp3, обложка cover.jpg (или cover.png) и episode.txt.
Нужны: python3 (3.9+), ffmpeg/ffprobe, gh (вход выполнен), git.
"""
import argparse
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

ROOT = Path(__file__).resolve().parent
DOCS = ROOT / "docs"
REGISTRY = DOCS / "episodes.json"
PODCAST_NS_UUID = uuid.UUID("ead4c236-bf58-58c6-a2c6-a6b28d128cb6")


class PublishError(Exception):
    pass


# ---------- чтение настроек ----------

def read_kv(path):
    data = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        data[k.strip()] = v.strip()
    return data


def load_config():
    cfg = read_kv(ROOT / "podcast.conf")
    env_file = ROOT / ".env"
    if env_file.exists():
        cfg.update(read_kv(env_file))
    for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        if os.environ.get(k):
            cfg[k] = os.environ[k]
    for k in ("title", "author", "description", "owner_email", "site_url", "github_repo"):
        if not cfg.get(k):
            raise PublishError("В podcast.conf не заполнено: " + k)
    cfg["site_url"] = cfg["site_url"].rstrip("/")
    return cfg


TIME_RE = re.compile(r"^\(?(\d{1,2}(?::\d{2}){1,2})\)?\s*[-–—.:]?\s+(.+)$")


def parse_bool(v):
    if v is None or v == "":
        return None
    v = v.strip().lower()
    if v in ("yes", "да", "true", "1"):
        return True
    if v in ("no", "нет", "false", "0"):
        return False
    raise PublishError("explicit: напишите yes или no, а не «%s»" % v)


def parse_time(s):
    parts = [int(p) for p in s.split(":")]
    sec = 0
    for p in parts:
        sec = sec * 60 + p
    return sec


def fmt_time(sec, force_hours=False):
    sec = int(round(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h or force_hours:
        return "%d:%02d:%02d" % (h, m, s)
    return "%02d:%02d" % (m, s)


def parse_episode_md(path):
    text = Path(path).read_text(encoding="utf-8")
    meta = {}
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", text, re.S)
    if not m:
        raise PublishError("Файл описания должен начинаться с блока --- ... ---")
    for line in m.group(1).splitlines():
        if ":" in line and not line.lstrip().startswith("#"):
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip()
    body = m.group(2)
    parts = re.split(r"^##\s*Главы\s*$", body, maxsplit=1, flags=re.M | re.I)
    description = parts[0].strip()
    chapters = []
    if len(parts) > 1:
        for line in parts[1].splitlines():
            line = line.strip().lstrip("-• ").strip()
            if not line:
                continue
            cm = TIME_RE.match(line)
            if not cm:
                raise PublishError("Не понял строку главы: " + line)
            chapters.append({"start": parse_time(cm.group(1)), "title": cm.group(2).strip()})
    if not meta.get("number") or not meta.get("title"):
        raise PublishError("В описании выпуска нужны поля number и title")
    if not description:
        raise PublishError("В файле нет текста описания выпуска")
    return meta, description, chapters


# ---------- проверки ----------

def run(cmd, **kw):
    r = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if r.returncode != 0:
        raise PublishError("Команда не удалась: %s\n%s" % (" ".join(map(str, cmd)), r.stderr.strip()[-2000:]))
    return r.stdout


def probe(path):
    out = run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)])
    return json.loads(out)


def check_chapters(chapters, duration):
    warnings = []
    if not chapters:
        warnings.append("Глав нет — выпуск выйдет без таймкодов.")
        return warnings
    if chapters[0]["start"] != 0:
        raise PublishError("Первая глава должна начинаться с 00:00")
    for a, b in zip(chapters, chapters[1:]):
        if b["start"] <= a["start"]:
            raise PublishError("Главы идут не по порядку: «%s» → «%s»" % (a["title"], b["title"]))
        if b["start"] - a["start"] < 30:
            warnings.append("Между «%s» и «%s» меньше 30 с — Spotify такие главы не покажет." % (a["title"], b["title"]))
    if chapters[-1]["start"] >= duration:
        raise PublishError("Глава «%s» начинается после конца файла" % chapters[-1]["title"])
    if len(chapters) < 3:
        warnings.append("Глав меньше трёх — Spotify и YouTube их не покажут.")
    return warnings


def prepare_cover(src, dst):
    """Квадрат 1400–3000 px, JPG без прозрачности. Возвращает путь к готовому файлу."""
    info = probe(src)["streams"][0]
    w, h = int(info["width"]), int(info["height"])
    if w != h:
        raise PublishError("Обложка %s не квадратная: %d×%d" % (src.name, w, h))
    if w < 1400:
        raise PublishError("Обложка %s меньше 1400×1400 (%d px)" % (src.name, w))
    size = min(w, 3000)
    run(["ffmpeg", "-y", "-v", "error", "-i", str(src),
         "-vf", "scale=%d:%d:flags=lanczos,format=yuvj444p" % (size, size),
         "-q:v", "2", str(dst)])
    return dst


def file_hash(path, n=8):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:n]


# ---------- сборка mp3 с главами ----------

def ffmeta_escape(s):
    return re.sub(r"([=;#\\\n])", r"\\\1", s)


def build_mp3(src_mp3, cover, chapters, duration, cfg, ep, out):
    lines = [";FFMETADATA1",
             "title=" + ffmeta_escape("%s. %s" % (ep["number"], ep["title"])),
             "album=" + ffmeta_escape(cfg["title"]),
             "artist=" + ffmeta_escape(cfg["author"]),
             "genre=Podcast",
             "track=" + str(ep["number"])]
    for i, ch in enumerate(chapters):
        end = chapters[i + 1]["start"] if i + 1 < len(chapters) else duration
        lines += ["[CHAPTER]", "TIMEBASE=1/1000",
                  "START=%d" % int(ch["start"] * 1000),
                  "END=%d" % int(end * 1000),
                  "title=" + ffmeta_escape(ch["title"])]
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
        meta_path = f.name
    try:
        run(["ffmpeg", "-y", "-v", "error",
             "-i", str(src_mp3), "-i", meta_path, "-i", str(cover),
             "-map", "0:a", "-map", "2:v",
             "-map_metadata", "1", "-map_chapters", "1",
             "-c", "copy", "-id3v2_version", "3",
             "-metadata:s:v", "title=Album cover", "-metadata:s:v", "comment=Cover (front)",
             "-disposition:v", "attached_pic", str(out)])
    finally:
        os.unlink(meta_path)


# ---------- лента и страница ----------

def audio_url(cfg, tag, filename):
    url = "https://github.com/%s/releases/download/%s/%s" % (cfg["github_repo"], tag, filename)
    if cfg.get("op3", "no").lower() in ("yes", "true", "1"):
        url = "https://op3.dev/e/" + url.split("://", 1)[1]
    return url


def description_text(ep):
    text = ep["description"]
    if ep.get("chapters"):
        force_h = ep["duration"] >= 3600
        text += "\n\nТаймкоды:\n" + "\n".join(
            "%s %s" % (fmt_time(c["start"], force_h), c["title"]) for c in ep["chapters"])
    return text


def description_html(ep):
    paras = [p.strip() for p in re.split(r"\n\s*\n", ep["description"]) if p.strip()]
    out = ["<p>%s</p>" % html.escape(p).replace("\n", "<br>") for p in paras]
    if ep.get("chapters"):
        force_h = ep["duration"] >= 3600
        out.append("<p>Таймкоды:<br>" + "<br>".join(
            "%s %s" % (fmt_time(c["start"], force_h), html.escape(c["title"])) for c in ep["chapters"]) + "</p>")
    return "\n".join(out)


def cdata(s):
    return "<![CDATA[" + s.replace("]]>", "]]]]><![CDATA[>") + "]]>"


def render_feed(cfg, episodes):
    site = cfg["site_url"]
    feed_url = site + "/feed.xml"
    podcast_guid = uuid.uuid5(PODCAST_NS_UUID, feed_url.split("://", 1)[1])
    explicit = "true" if cfg.get("explicit", "false").lower() == "true" else "false"
    now = format_datetime(datetime.now(timezone.utc))
    x = []
    x.append('<?xml version="1.0" encoding="UTF-8"?>')
    x.append('<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" '
             'xmlns:content="http://purl.org/rss/1.0/modules/content/" '
             'xmlns:atom="http://www.w3.org/2005/Atom" '
             'xmlns:podcast="https://podcastindex.org/namespace/1.0" '
             'xmlns:psc="http://podlove.org/simple-chapters">')
    x.append("<channel>")
    x.append("<title>%s</title>" % escape(cfg["title"]))
    x.append("<link>%s/</link>" % escape(site))
    x.append('<atom:link href=%s rel="self" type="application/rss+xml"/>' % quoteattr(feed_url))
    x.append("<language>%s</language>" % escape(cfg.get("language", "ru")))
    x.append("<description>%s</description>" % cdata(cfg["description"]))
    x.append("<lastBuildDate>%s</lastBuildDate>" % now)
    x.append("<copyright>%s</copyright>" % escape("© %d %s" % (datetime.now().year, cfg["author"])))
    x.append("<itunes:author>%s</itunes:author>" % escape(cfg["author"]))
    if cfg.get("subtitle"):
        x.append("<itunes:subtitle>%s</itunes:subtitle>" % escape(cfg["subtitle"]))
    x.append("<itunes:summary>%s</itunes:summary>" % cdata(cfg["description"]))
    x.append("<itunes:owner><itunes:name>%s</itunes:name><itunes:email>%s</itunes:email></itunes:owner>"
             % (escape(cfg.get("owner_name", cfg["author"])), escape(cfg["owner_email"])))
    x.append("<itunes:image href=%s/>" % quoteattr(site + "/" + cfg.get("show_cover", "cover.jpg")))
    x.append("<image><url>%s</url><title>%s</title><link>%s/</link></image>"
             % (escape(site + "/" + cfg.get("show_cover", "cover.jpg")), escape(cfg["title"]), escape(site)))
    cat = cfg.get("category", "News")
    sub = cfg.get("subcategory")
    if sub:
        x.append('<itunes:category text=%s><itunes:category text=%s/></itunes:category>'
                 % (quoteattr(cat), quoteattr(sub)))
    else:
        x.append("<itunes:category text=%s/>" % quoteattr(cat))
    x.append("<itunes:explicit>%s</itunes:explicit>" % explicit)
    x.append("<itunes:type>episodic</itunes:type>")
    x.append("<podcast:guid>%s</podcast:guid>" % podcast_guid)
    for ep in sorted(episodes, key=lambda e: e["pub_date"], reverse=True):
        x.append("<item>")
        x.append("<title>%s</title>" % escape(ep["title"]))
        x.append("<itunes:title>%s</itunes:title>" % escape(ep["title"]))
        x.append("<itunes:episode>%d</itunes:episode>" % ep["number"])
        x.append("<itunes:episodeType>full</itunes:episodeType>")
        x.append('<guid isPermaLink="false">%s</guid>' % escape(ep["guid"]))
        x.append("<link>%s/#ep%d</link>" % (escape(site), ep["number"]))
        x.append("<pubDate>%s</pubDate>" % format_datetime(datetime.fromisoformat(ep["pub_date"])))
        x.append("<description>%s</description>" % cdata(description_text(ep)))
        x.append("<content:encoded>%s</content:encoded>" % cdata(description_html(ep)))
        x.append('<enclosure url=%s length="%d" type="audio/mpeg"/>' % (quoteattr(ep["audio_url"]), ep["audio_bytes"]))
        x.append("<itunes:duration>%d</itunes:duration>" % int(ep["duration"]))
        ep_explicit = explicit if ep.get("explicit") is None else ("true" if ep["explicit"] else "false")
        x.append("<itunes:explicit>%s</itunes:explicit>" % ep_explicit)
        if ep.get("cover"):
            x.append("<itunes:image href=%s/>" % quoteattr(site + "/" + ep["cover"]))
        if ep.get("chapters"):
            x.append('<podcast:chapters url=%s type="application/json+chapters"/>'
                     % quoteattr(site + "/" + ep["chapters_json"]))
            x.append('<psc:chapters version="1.2">')
            for c in ep["chapters"]:
                x.append('<psc:chapter start="%s.000" title=%s/>' % (fmt_time(c["start"], True), quoteattr(c["title"])))
            x.append("</psc:chapters>")
        x.append("</item>")
    x.append("</channel>")
    x.append("</rss>")
    return "\n".join(x) + "\n"


def render_index(cfg, episodes):
    site = cfg["site_url"]
    links = [(n, cfg.get("link_" + k)) for k, n in
             (("apple", "Apple Podcasts"), ("spotify", "Spotify"), ("youtube", "YouTube"), ("yandex", "Яндекс Музыка"))]
    links = [(n, u) for n, u in links if u]
    links.append(("RSS", site + "/feed.xml"))
    items = []
    for ep in sorted(episodes, key=lambda e: e["pub_date"], reverse=True):
        cover = html.escape(ep.get("cover") or cfg.get("show_cover", "cover.jpg"))
        chapters = ""
        if ep.get("chapters"):
            force_h = ep["duration"] >= 3600
            chapters = "<ol class=ch>" + "".join(
                '<li><a href="#" data-t="%d">%s</a> %s</li>' % (c["start"], fmt_time(c["start"], force_h), html.escape(c["title"]))
                for c in ep["chapters"]) + "</ol>"
        items.append(
            '<article id="ep%d"><img src="%s" alt="" loading="lazy"><div><h2>%d. %s</h2>'
            '<time>%s</time>%s<audio controls preload="none" src="%s"></audio>%s</div></article>'
            % (ep["number"], cover, ep["number"], html.escape(ep["title"]),
               ep["pub_date"][:10], description_html({"description": ep["description"]}),
               html.escape(ep["audio_url"]), chapters))
    return """<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<link rel="alternate" type="application/rss+xml" title="{title}" href="feed.xml">
<style>
body{{font:17px/1.5 Georgia,serif;max-width:760px;margin:40px auto;padding:0 20px;color:#111;background:#fff}}
header{{display:flex;gap:20px;align-items:center;margin-bottom:40px}}header img{{width:140px;height:140px}}
h1{{margin:0;font-size:32px}}nav a{{margin-right:14px}}
article{{display:flex;gap:20px;border-top:1px solid #ddd;padding:24px 0}}article img{{width:120px;height:120px;flex:none}}
h2{{margin:0 0 4px;font-size:21px}}time{{color:#777;font-size:14px}}audio{{width:100%;margin:10px 0}}
.ch{{font-size:15px;padding-left:20px}}.ch a{{font-family:monospace}}
@media(max-width:560px){{article{{flex-direction:column}}}}
</style></head><body>
<header><img src="{cover}" alt=""><div><h1>{title}</h1><p>{desc}</p><nav>{links}</nav></div></header>
{items}
<script>
document.querySelectorAll('.ch a').forEach(function(a){{a.onclick=function(e){{e.preventDefault();
var au=a.closest('article').querySelector('audio');au.currentTime=+a.dataset.t;au.play();}};}});
</script>
</body></html>
""".format(title=html.escape(cfg["title"]), cover=html.escape(cfg.get("show_cover", "cover.jpg")),
           desc=html.escape(cfg["description"]),
           links=" ".join('<a href="%s">%s</a>' % (html.escape(u), html.escape(n)) for n, u in links),
           items="\n".join(items))


def load_registry():
    if REGISTRY.exists():
        return json.loads(REGISTRY.read_text(encoding="utf-8"))
    return []


def write_site(cfg, episodes):
    DOCS.mkdir(exist_ok=True)
    REGISTRY.write_text(json.dumps(episodes, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (DOCS / "feed.xml").write_text(render_feed(cfg, episodes), encoding="utf-8")
    (DOCS / "index.html").write_text(render_index(cfg, episodes), encoding="utf-8")
    host = urllib.parse.urlparse(cfg["site_url"]).hostname
    if host and not host.endswith("github.io"):
        (DOCS / "CNAME").write_text(host + "\n", encoding="utf-8")
    (DOCS / ".nojekyll").write_text("", encoding="utf-8")


# ---------- выкладка ----------

def release_exists(cfg, tag):
    return subprocess.run(["gh", "release", "view", tag, "--repo", cfg["github_repo"]],
                          capture_output=True).returncode == 0


def gh_release(cfg, tag, title, files, force):
    repo = cfg["github_repo"]
    if release_exists(cfg, tag):
        if not force:
            raise PublishError("Релиз %s уже есть. Чтобы заменить файлы, добавьте --force" % tag)
        run(["gh", "release", "upload", tag, "--repo", repo, "--clobber"] + [str(f) for f in files])
    else:
        run(["gh", "release", "create", tag, "--repo", repo, "--title", title,
             "--notes", "Аудио выпуска. Лента: %s/feed.xml" % cfg["site_url"]] + [str(f) for f in files])


def git_push(message):
    run(["git", "-C", str(ROOT), "add", "docs"])
    if subprocess.run(["git", "-C", str(ROOT), "diff", "--cached", "--quiet"]).returncode == 0:
        print("  лента не изменилась")
        return
    run(["git", "-C", str(ROOT), "commit", "-m", message])
    run(["git", "-C", str(ROOT), "push"])


def telegram_post(cfg, ep, cover_path):
    token, chat = cfg.get("TELEGRAM_BOT_TOKEN"), cfg.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("  Telegram не настроен — пропускаю")
        return
    links = [(n, cfg.get("link_" + k)) for k, n in
             (("apple", "Apple Podcasts"), ("spotify", "Spotify"), ("youtube", "YouTube"), ("yandex", "Яндекс Музыка"))]
    links = [(n, u) for n, u in links if u] or [("Слушать", cfg["site_url"] + "/#ep%d" % ep["number"])]
    head = "<b>%s</b>\n\n<b>%d. %s</b>\n\n" % (html.escape(cfg["title"]), ep["number"], html.escape(ep["title"]))
    tail = "\n\n" + " · ".join('<a href="%s">%s</a>' % (html.escape(u), html.escape(n)) for n, u in links)
    desc = ep["description"].split("\n\n")[0]
    room = 1000 - len(head) - len(tail)
    if len(desc) > room:
        desc = desc[:room - 1].rsplit(" ", 1)[0] + "…"
    caption = head + html.escape(desc) + tail
    boundary = "----lp" + uuid.uuid4().hex
    parts = []
    for k, v in (("chat_id", chat), ("caption", caption), ("parse_mode", "HTML")):
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (boundary, k, v)).encode())
    parts.append(("--%s\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"cover.jpg\"\r\n"
                  "Content-Type: image/jpeg\r\n\r\n" % boundary).encode() + Path(cover_path).read_bytes() + b"\r\n")
    parts.append(("--%s--\r\n" % boundary).encode())
    req = urllib.request.Request("https://api.telegram.org/bot%s/sendPhoto" % token, data=b"".join(parts),
                                 headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
    with urllib.request.urlopen(req, timeout=60) as r:
        if not json.loads(r.read()).get("ok"):
            raise PublishError("Telegram не принял пост")
    print("  пост в Telegram отправлен")


def print_summary(ep, previous):
    line = "-" * 60
    print(line)
    print("Выпуск %d: %s%s" % (ep["number"], ep["title"], "   (УЖЕ ОПУБЛИКОВАН — будет обновлён)" if previous else ""))
    print("Длительность: %s   Мат: %s   Обложка: %s" % (
        fmt_time(ep["duration"], True), {True: "да", False: "нет", None: "как у шоу"}[ep.get("explicit")],
        "своя" if ep.get("cover") else "обложка шоу"))
    print()
    print(ep["description"])
    if ep.get("chapters"):
        print()
        print("Главы:")
        for c in ep["chapters"]:
            print("  %s  %s" % (fmt_time(c["start"], True), c["title"]))
    print(line)


# ---------- главное ----------

def publish(folder, dry_run, force, no_telegram):
    cfg = load_config()
    folder = Path(folder).expanduser().resolve()
    ep_file = next((folder / n for n in ("episode.txt", "episode.md") if (folder / n).exists()), None)
    if ep_file is None:
        raise PublishError("В папке выпуска нет файла episode.txt (образец — в shablon-vypuska)")
    meta, description, chapters = parse_episode_md(ep_file)
    mp3s = sorted(folder.glob("*.mp3"))
    if len(mp3s) != 1:
        raise PublishError("В папке должен быть ровно один .mp3, найдено: %d" % len(mp3s))
    covers = [p for p in (folder / "cover.jpg", folder / "cover.jpeg", folder / "cover.png") if p.exists()]
    number = int(meta["number"])
    tag = "ep%03d" % number
    
    if not dry_run and not force and release_exists(cfg, tag):
        raise PublishError("Релиз %s уже есть. Чтобы заменить файлы, добавьте --force" % tag)

    info = probe(mp3s[0])
    duration = float(info["format"]["duration"])
    for w in check_chapters(chapters, duration):
        print("  ! " + w)

    global DOCS, REGISTRY
    if dry_run:
        # проверочный прогон работает с копией ленты в dry-run/docs, настоящую docs не трогает
        keep_docs = ROOT / "dry-run" / "docs"
        shutil.copytree(DOCS, keep_docs, dirs_exist_ok=True)
        DOCS, REGISTRY = keep_docs, keep_docs / "episodes.json"
    work = Path(tempfile.mkdtemp(prefix="lp-"))
    try:
        cover_rel = None
        cover_file = None
        if covers:
            tmp_cover = prepare_cover(covers[0], work / "cover.jpg")
            cover_rel = "covers/%s-%s.jpg" % (tag, file_hash(tmp_cover))
            (DOCS / "covers").mkdir(parents=True, exist_ok=True)
            cover_file = DOCS / cover_rel
            for old in (DOCS / "covers").glob(tag + "-*.jpg"):
                old.unlink()
            shutil.copy(tmp_cover, cover_file)
        else:
            print("  ! Обложки выпуска нет — будет обложка шоу")
            cover_file = DOCS / cfg.get("show_cover", "cover.jpg")
            if not cover_file.exists():
                raise PublishError("Нет ни cover.jpg в папке выпуска, ни docs/%s" % cfg.get("show_cover", "cover.jpg"))
            tmp_cover = cover_file

        ep = {"number": number, "title": meta["title"]}
        out_name = "liniya-partii-%03d.mp3" % number
        out_mp3 = work / out_name
        build_mp3(mp3s[0], tmp_cover, chapters, duration, cfg, ep, out_mp3)

        chapters_rel = None
        if chapters:
            chapters_rel = "chapters/%s.json" % tag
            (DOCS / "chapters").mkdir(parents=True, exist_ok=True)
            (DOCS / chapters_rel).write_text(json.dumps(
                {"version": "1.2.0", "chapters": [{"startTime": c["start"], "title": c["title"]} for c in chapters]},
                ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        episodes = [e for e in load_registry() if e["number"] != number]
        previous = [e for e in load_registry() if e["number"] == number]
        if meta.get("date"):
            pub = datetime.fromisoformat(meta["date"])
            if pub.tzinfo is None:
                pub = pub.astimezone()
        elif previous:
            pub = datetime.fromisoformat(previous[0]["pub_date"])
        else:
            pub = datetime.now().astimezone().replace(microsecond=0)
        ep.update({
            "guid": previous[0]["guid"] if previous else "liniya-partii-%s" % tag,
            "pub_date": pub.isoformat(),
            "description": description,
            "chapters": chapters,
            "chapters_json": chapters_rel,
            "cover": cover_rel,
            "duration": round(duration, 1),
            "audio_url": audio_url(cfg, tag, out_name),
            "audio_bytes": out_mp3.stat().st_size,
            "explicit": parse_bool(meta.get("explicit")),
        })
        episodes.append(ep)
        write_site(cfg, episodes)
        print_summary(ep, previous)

        if dry_run:
            keep = ROOT / "dry-run"
            shutil.copy(out_mp3, keep / out_name)
            print("  Проверка без выкладки: всё собрано в папке dry-run (mp3 с главами и лента dry-run/docs/feed.xml)")
            return

        print("  загружаю аудио в релиз %s…" % tag)
        gh_release(cfg, tag, "%d. %s" % (number, meta["title"]), [out_mp3], force)
        print("  публикую ленту…")
        git_push("Выпуск %d: %s" % (number, meta["title"]))
        # включить HTTPS для сайта, если GitHub уже выпустил сертификат (повторно — безвредно)
        subprocess.run(["gh", "api", "-X", "PUT", "repos/%s/pages" % cfg["github_repo"], "-F", "https_enforced=true"],
                       capture_output=True)
        if not no_telegram and not previous:
            telegram_post(cfg, ep, cover_file)
        print("Готово. Площадки подхватят выпуск из ленты в течение нескольких часов.")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser(description="Публикация выпуска «Линии партии»")
    ap.add_argument("folder", nargs="?", help="папка выпуска")
    ap.add_argument("--dry-run", action="store_true", help="собрать локально, ничего не выкладывать")
    ap.add_argument("--force", action="store_true", help="заменить аудио уже опубликованного выпуска")
    ap.add_argument("--no-telegram", action="store_true", help="не постить в Telegram")
    ap.add_argument("--rebuild", action="store_true", help="пересобрать ленту и страницу")
    a = ap.parse_args()
    try:
        if a.rebuild:
            cfg = load_config()
            write_site(cfg, load_registry())
            print("Лента и страница пересобраны в docs/")
            if not a.dry_run:
                git_push("Пересборка ленты")
        elif a.folder:
            publish(a.folder, a.dry_run, a.force, a.no_telegram)
        else:
            ap.print_help()
    except PublishError as e:
        print("Ошибка: %s" % e, file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
