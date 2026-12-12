"""Collect public Douyin pages through the selected local Ego desktop session."""

from __future__ import annotations

import json
import platform
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import Field

from .models import Record
from .watch_store import Creator, PollCursor, VideoId, Work, WorkInput


class LocalCaptureError(RuntimeError):
    """Local desktop capture could not safely advance."""


class VideoMedia(Record):
    audio: str = Field(max_length=6000)
    duration: float = Field(gt=0)
    author_id: str


class CreatorLink(Record):
    url: str = Field(min_length=1, max_length=2048)


class ResolvedCreator(Record):
    title: str
    url: str


_CREATOR_CAPTURE = r"""
const locate=()=>{
  if(/^\/user\/[A-Za-z0-9_-]{6,160}\/?$/.test(location.pathname)){
    const title=document.querySelector('[data-e2e="user-detail"] h1')?.innerText.trim();
    return title ? {title,url:location.origin+location.pathname} : null;
  }
  if(!/^\/video\/\d{12,24}\/?$/.test(location.pathname))return null;
  const creators=new Map();
  for(const link of document.querySelectorAll('[data-e2e="user-info"] a[href]')){
    const url=new URL(link.href);
    const title=link.innerText.trim();
    if(title && url.origin===location.origin && /^\/user\/[A-Za-z0-9_-]{6,160}\/?$/.test(url.pathname)){
      creators.set(url.pathname,{title,url:url.origin+url.pathname});
    }
  }
  return creators.size===1 ? creators.values().next().value : null;
};
await page.waitForFunction(locate,undefined,{timeout:12000});
const result=await page.evaluate(locate);
"""


def resolve_creator(link: CreatorLink) -> ResolvedCreator:
    """Normalize a Douyin share URL and read its creator from the visible page."""
    urls = set(re.findall(r"https://[^\s<>，。；、]+", link.url))
    if len(urls) != 1:
        raise ValueError("请粘贴一个抖音主页、视频或分享链接")
    parsed = urlsplit(urls.pop())
    canonical = parsed.netloc == "www.douyin.com" and re.fullmatch(
        r"/(?:user/[A-Za-z0-9_-]{6,160}|video/\d{12,24})/?", parsed.path,
    )
    short = parsed.netloc == "v.douyin.com" and re.fullmatch(r"/[A-Za-z0-9_-]{3,64}/?", parsed.path)
    if not (canonical or short):
        raise ValueError("请粘贴一个抖音主页、视频或分享链接")
    target = f"https://{parsed.netloc}{parsed.path}"
    return ResolvedCreator.model_validate_json(_browser_payload(target, _CREATOR_CAPTURE, []))


_PROFILE_CAPTURE = r"""
const readProfile=({waiting,previous=[]})=>{
  const workList=document.querySelector('[data-e2e="user-post-list"],[data-e2e="user-post-list-container"]');
  const area=workList||document.querySelector(".route-scroll-container");
  const cards=[...(area?.querySelectorAll('a[href^="/video/"]')||[])].map(a=>({
    id:a.getAttribute("href").split("/")[2],
    title:(a.querySelector("img")?.alt||a.innerText).replace(/^[^：]{1,50}：/,"").trim().slice(0,900),
    pinned:a.innerText.trimStart().startsWith("置顶"),
  })).filter(x=>/^\d{12,24}$/.test(x.id)&&x.title);
  const visible=node=>node.getClientRects().length>0;
  const text=node=>node.innerText.trim().replace(/\s+/g," ");
  const tabs=document.querySelectorAll(
    '[data-e2e="user-tab-post"],[data-e2e="user-detail"] [role="tab"][aria-selected="true"]'
  );
  const empty=!cards.length && [...tabs].some(node=>
    visible(node) && !node.closest('a[href^="/video/"]') && /^作品\s*0$/.test(text(node))
  );
  const footers=workList?.querySelectorAll('[data-e2e="list-end"],:scope > [role="status"]')||[];
  const end=[...footers].some(node=>
    visible(node) && !node.closest('a,article,li,[role="listitem"],[data-e2e="user-post-item"]')
    && !node.querySelector('a[href^="/video/"]') && /^(?:没有更多作品|没有更多了)$/.test(text(node))
  );
  const reachedEnd=empty||end;
  if(waiting && !reachedEnd && !cards.some(x=>!previous.includes(x.id)))return null;
  return {cards,reachedEnd};
};
await page.waitForFunction(readProfile,{waiting:true},{timeout:10000});
const cutoff=BigInt(highWater??"0");
const needsCoverage=highWater!==null || known.length>0;
let snapshot=await page.evaluate(readProfile,{waiting:false});
const observed=new Map();
const remember=cards=>{
  for(const card of cards){
    const prior=observed.get(card.id);
    observed.set(card.id, prior?.pinned && !card.pinned ? prior : card);
  }
};
remember(snapshot.cards);
let headIds=[...observed.values()].filter(x=>!x.pinned).map(x=>x.id);
let pages=0;
while(pages<(historyPages||8) && !snapshot.reachedEnd){
  if(!historyPages && [...observed.values()].some(x=>!x.pinned && (!needsCoverage || known.includes(x.id))))break;
  const before=[...observed.keys()];
  await page.evaluate(()=>{
    const scroller=document.querySelector(".route-scroll-container")||document.scrollingElement;
    if(scroller)scroller.scrollTop=scroller.scrollHeight;
  });
  await page.waitForFunction(readProfile,{waiting:true,previous:before},{timeout:2000}).catch(()=>false);
  snapshot=await page.evaluate(readProfile,{waiting:false});
  remember(snapshot.cards);
  if(!headIds.length)headIds=[...observed.values()].filter(x=>!x.pinned).map(x=>x.id);
  if(observed.size===before.length)break;
  pages++;
}
const list=[...observed.values()];
const pinnedIds=list.filter(x=>x.pinned).map(x=>x.id);
headIds=headIds.filter(id=>!observed.get(id).pinned);
const hasOverlap=list.some(x=>!x.pinned&&known.includes(x.id));
if(!historyPages && needsCoverage && !hasOverlap && !snapshot.reachedEnd){
  throw new Error("未找到上次作品水位");
}
if(!historyPages && !headIds.length && !snapshot.reachedEnd){
  throw new Error("未确认主页作品水位");
}
const updates=needsCoverage
  ? list.filter(x=>BigInt(x.id)>cutoff)
  : list;
const result={
  works:(historyPages?list:updates).map(({id,title})=>({id,title})),
  pages,reached_end:snapshot.reachedEnd,head_ids:headIds,pinned_ids:pinnedIds,
};
"""

_VIDEO_CAPTURE = r"""
const locate=()=> {
  const ready=[...document.querySelectorAll("video")].find(v=>v.duration>0);
  const audio=performance.getEntriesByType("resource").map(r=>r.name).find(u=>u.includes("/media-audio-"));
  const authors=new Set([...document.querySelectorAll('[data-e2e="user-info"] a[href]')]
    .filter(link=>link.innerText.trim() && new URL(link.href).origin===location.origin)
    .map(link=>new URL(link.href).pathname.match(/^\/user\/([A-Za-z0-9_-]{6,160})\/?$/)?.[1])
    .filter(Boolean));
  if(!ready||!audio||authors.size!==1)return null;
  return {audio,duration:ready.duration,author_id:[...authors][0]};
};
await page.waitForFunction(locate,undefined,{timeout:12000});
const result=await page.evaluate(locate);
"""


def _binary(name: str) -> str | None:
    current = shutil.which(name)
    if current:
        return current
    paths = (Path.home() / ".local/bin" / name, Path("/opt/homebrew/bin") / name)
    return next((str(path) for path in paths if path.is_file()), None)


def _browser_payload(
    url: str, job: str, known: Sequence[str], *, history_pages: int = 0, high_water: str | None = None,
) -> str:
    if sys.platform != "darwin" or not (ego := _binary("ego-browser")):
        raise LocalCaptureError("本机 Ego Browser 不可用")
    with TemporaryDirectory(prefix="tsp-wiki-douyin-") as scratch:
        output = Path(scratch) / "capture.json"
        target = json.dumps(url)
        name = json.dumps(f"TSP Wiki 抖音检查 {uuid4().hex[:8]}")
        script = rf'''
const fs = await import("node:fs/promises");
const task = await taskSpace({name});
const page = task.page("p1");
const known = {json.dumps(known)};
const highWater = {json.dumps(high_water)};
const historyPages = {history_pages};
try {{
  await page.goto({target}, {{timeout:11000}});
  const resolved = new URL(await page.url());
  if (resolved.origin !== "https://www.douyin.com") throw new Error("作品跳转");
  if ({json.dumps(job in (_PROFILE_CAPTURE, _VIDEO_CAPTURE))} &&
      resolved.pathname.replace(/\/$/, "") !== new URL({target}).pathname) throw new Error("作品跳转");
  {job}
  await fs.writeFile({json.dumps(str(output))}, JSON.stringify(result),{{mode:0o600}});
}} finally {{
  await task.finish({{keep:[]}});
}}
'''
        try:
            result = subprocess.run(
                [ego, "nodejs"], input=script, capture_output=True, text=True, timeout=95 if history_pages else 55,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise LocalCaptureError("本机浏览器采集超时或无法启动") from exc
        if result.returncode != 0 or not output.is_file():
            if "未找到上次作品水位" in result.stderr:
                raise LocalCaptureError("本次读取范围未覆盖上次作品水位，等待复核")
            if "未确认主页作品水位" in result.stderr:
                raise LocalCaptureError("尚未读取到普通作品或主页终点，等待重试")
            raise LocalCaptureError("作品页面不可读。请检查本机浏览器或抖音登录状态")
        return output.read_text(encoding="utf-8")


def discover(creator: Creator, cursor: PollCursor | None) -> ProfileDiscovery:
    """Identify profile cards through the browser without exporting session cookies."""
    if cursor is None or cursor.needs_baseline:
        cursor = PollCursor(high_water=None)
    payload = _browser_payload(creator.url, _PROFILE_CAPTURE, cursor.ids, high_water=cursor.high_water)
    result = ProfileDiscovery.model_validate_json(payload)
    if not (set(result.head_ids) - set(result.pinned_ids)) and not result.reached_end:
        raise LocalCaptureError("尚未读取到普通作品或主页终点，等待重试")
    return result


class ProfileDiscovery(Record):
    works: tuple[WorkInput, ...]
    pages: int = Field(ge=0, le=32)
    reached_end: bool
    head_ids: tuple[VideoId, ...] = ()
    pinned_ids: tuple[VideoId, ...] = ()


def discover_history(creator: Creator, pages: int) -> ProfileDiscovery:
    return ProfileDiscovery.model_validate_json(
        _browser_payload(creator.url, _PROFILE_CAPTURE, [], history_pages=pages),
    )


def readiness() -> dict[str, bool]:
    """Describe local dependencies without launching or signing into the browser."""
    return {
        "browser": sys.platform == "darwin" and bool(_binary("ego-browser")),
        "transcriber": sys.platform == "darwin" and platform.machine() == "arm64" and bool(
            _binary("uv") and _binary("ffmpeg") and _model_directory().is_dir(),
        ),
    }


def _model_directory() -> Path:
    import os

    return Path(os.environ.get("TSP_WIKI_WHISPER_MODEL", Path.home() / "models/whisper-large-v3")).expanduser()


def read_video(work: Work) -> str:
    """Download only the audio advertised by the visible work and transcribe locally."""
    uv, curl, ffmpeg = _binary("uv"), _binary("curl"), _binary("ffmpeg")
    model = _model_directory()
    if uv is None or curl is None or ffmpeg is None or not readiness()["transcriber"]:
        raise LocalCaptureError("本机转写工具或已下载的模型不可用")
    media = VideoMedia.model_validate_json(
        _browser_payload(f"https://www.douyin.com/video/{work.id}", _VIDEO_CAPTURE, []),
    )
    if media.author_id != work.author_id:
        raise LocalCaptureError("作品作者与订阅账号不一致")
    parsed = urlsplit(media.audio)
    if parsed.scheme != "https" or parsed.hostname is None or not parsed.hostname.endswith(".douyinvod.com"):
        raise LocalCaptureError("作品音轨来源不可识别")
    if media.duration > 900:
        raise LocalCaptureError("作品超过 15 分钟的自动转写窗口")
    script = Path(__file__).with_name("_watch_transcribe.py")
    with TemporaryDirectory(prefix="tsp-wiki-audio-") as scratch:
        audio = Path(scratch) / "video.m4a"
        try:
            subprocess.run(
                [curl, "-fsS", "--proto", "=https", "--max-time", "30", "--max-filesize", "50000000",
                 "-e", "https://www.douyin.com/", media.audio, "-o", str(audio)],
                capture_output=True, check=True, timeout=35,
            )
            result = subprocess.run(
                [uv, "run", "--script", str(script), str(audio), str(model), ffmpeg],
                capture_output=True, check=True, text=True, timeout=300,
            )
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            raise LocalCaptureError("作品音轨读取或本机转写未完成") from exc
    transcript = result.stdout.strip()
    if len(transcript) < 40 or len(transcript) > 30000:
        raise LocalCaptureError("转写内容不足或超出自动归纳窗口")
    return transcript
