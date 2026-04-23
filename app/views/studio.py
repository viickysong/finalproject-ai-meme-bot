"""AI Studio UI + JSON APIs (Gemini agents, memegen renders, ffmpeg video)."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import secrets
import shutil
from pathlib import Path

from PIL import Image
from sanic import Blueprint, exceptions, response
from sanic.request import Request
from sanic_ext import openapi

from app import settings
from meme_agents import (
    fallback_image,
    gemini_service,
    memegen_bridge,
    platforms,
    project_manager,
    prompts,
    tools,
    video,
)

logger = logging.getLogger(__name__)

blueprint = Blueprint("Studio", url_prefix="/studio")


async def _run_extract_trend_context_if_trend_aware(
    project_id: str, body: dict, *, tab: str
) -> dict | None:
    """
    When the user wants trend-aware output, run extractTrendContext (web search)
    immediately before generation so trend_context.json is fresh.
    """
    trend_aware = bool(body.get("trend_aware") or body.get("trendAware"))
    if not trend_aware:
        return None
    base = project_manager.ensure_project(project_id)
    profile = project_manager.read_json_dict(base / "user_profile.json")
    ctx = project_manager.read_json_dict(base / "context_plan.json")
    platform = (body.get("platform") or ctx.get("target_platform") or "social").strip()
    audience = (
        body.get("audience")
        or profile.get("audience")
        or profile.get("social_group")
        or ""
    ).strip()
    humor = (
        body.get("humor_style")
        or profile.get("humor_style")
        or ctx.get("humor_style")
        or ""
    ).strip()
    social = (body.get("social_context") or audience or "").strip()
    meme_types = {
        "1": "cartoon / illustrated meme pack",
        "2": "anchor-photo personalized meme pack",
        "3": "short vertical meme video",
    }
    meme_type = (body.get("meme_type") or meme_types.get(tab, "memes")).strip()
    terms = [platform, audience, humor, social, meme_type]
    terms = [t for t in terms if t]
    return await asyncio.to_thread(
        tools.extractTrendContext,
        project_id,
        platform=platform,
        audience=audience,
        meme_type=meme_type,
        social_context=social,
        search_terms=terms,
    )


@blueprint.get("/")
@openapi.exclude(True)
async def studio_index(_request: Request):
    path = settings.ROOT / "app" / "static" / "studio" / "index.html"
    return await response.file(path)


@blueprint.get("/files/<project_id>/<path:path>")
@openapi.exclude(True)
async def serve_file(request: Request, project_id: str, path: str):
    if not project_manager.validate_project_id(project_id):
        raise exceptions.BadRequest("Bad project id")
    base = project_manager.project_path(project_id)
    target = project_manager.safe_public_path(base, *path.split("/"))
    if target is None or not target.is_file():
        raise exceptions.NotFound("File not found")
    return await response.file(target)


@blueprint.post("/api/session")
@openapi.exclude(True)
async def create_session(_request: Request):
    pid = project_manager.create_project()
    return response.json({"project_id": pid})


@blueprint.get("/api/session/<project_id>")
@openapi.exclude(True)
async def get_session(_request: Request, project_id: str):
    try:
        base = project_manager.ensure_project(project_id)
    except FileNotFoundError:
        raise exceptions.NotFound("session") from None
    out = {}
    for name in (
        "user_profile.json",
        "context_plan.json",
        "trend_context.json",
    ):
        p = base / name
        if p.exists():
            out[name.replace(".json", "")] = project_manager.read_json(p)
    return response.json(out)


@blueprint.get("/api/session/<project_id>/outputs")
@openapi.exclude(True)
async def list_outputs(_request: Request, project_id: str):
    try:
        project_manager.ensure_project(project_id)
    except FileNotFoundError:
        raise exceptions.NotFound("session") from None
    return response.json(tools.listProjectImageAssets(project_id))


@blueprint.patch("/api/session/<project_id>/profile")
@openapi.exclude(True)
async def patch_profile(request: Request, project_id: str):
    body = request.json or {}
    merged = tools.buildUserProfile(project_id, body)
    return response.json(merged)


@blueprint.post("/api/session/<project_id>/context")
@openapi.exclude(True)
async def post_context(request: Request, project_id: str):
    body = request.json or {}
    merged = tools.planSocialContext(project_id, body)
    return response.json(merged)


@blueprint.post("/api/trends")
@openapi.exclude(True)
async def run_trends(request: Request):
    body = request.json or {}
    project_id = body.get("project_id", "")
    if not project_id:
        return response.json({"error": "project_id required"}, status=400)
    project_manager.ensure_project(project_id)
    use = body.get("use_trends", False)
    if not use:
        data = tools.writeSkippedTrendContext(
            project_id, "Manual update: user did not request web trend search"
        )
    else:
        platform = body.get("platform", "general")
        audience = body.get("audience", "")
        meme_type = body.get("meme_type", "meme / short-form social")
        social = body.get("social_context", audience)
        terms = body.get("search_terms") or []
        if not isinstance(terms, list):
            terms = []
        data = tools.extractTrendContext(
            project_id,
            platform=platform,
            audience=audience,
            meme_type=meme_type,
            social_context=social,
            search_terms=terms,
        )
    return response.json(data)


@blueprint.post("/api/translate")
@openapi.exclude(True)
async def translate_endpoint(request: Request):
    """Copywriting translation (translateCopywriting tool)."""
    body = request.json or {}
    pid = body.get("project_id")
    pid = pid if pid else None
    visual = str(body.get("visual_style_hint", "") or "")
    if pid and not visual.strip():
        try:
            base = project_manager.ensure_project(pid)
            visual = str(
                project_manager.read_json_dict(base / "context_plan.json").get(
                    "visual_style", ""
                )
                or ""
            )
        except FileNotFoundError:
            return response.json({"error": "Unknown project_id"}, status=404)
    try:
        result = await asyncio.to_thread(
            tools.translateCopywriting,
            str(body.get("original_text", "")),
            str(body.get("target_language", "")),
            platform=str(body.get("platform", "") or ""),
            vibe=str(body.get("vibe", "") or ""),
            visual_style_hint=visual,
            humor_style=str(body.get("humor_style", "") or ""),
            project_id=pid,
        )
    except ValueError as e:
        return response.json({"error": str(e)}, status=400)
    except Exception as e:
        logger.exception("translate")
        return response.json({"error": str(e)}, status=500)
    return response.json(result)


@blueprint.post("/api/chat")
@openapi.exclude(True)
async def chat(request: Request):
    body = request.json or {}
    tab = str(body.get("tab", "1"))
    project_id = body.get("project_id", "")
    if not project_id:
        return response.json({"error": "project_id required"}, status=400)
    project_manager.ensure_project(project_id)
    history = body.get("messages", [])
    user_message = body.get("message", "")
    if not user_message:
        return response.json({"error": "message required"}, status=400)

    if tab == "1":
        system = prompts.TAB1_AGENT
    elif tab == "2":
        system = prompts.TAB2_AGENT
    else:
        system = prompts.TAB3_AGENT

    try:
        reply = await asyncio.to_thread(
            gemini_service.chat_turn,
            system,
            history,
            user_message,
        )
    except Exception as e:
        logger.exception("chat")
        return response.json({"error": str(e)}, status=500)
    return response.json({"reply": reply})


@blueprint.post("/api/generate/cartoon")
@openapi.exclude(True)
async def generate_cartoon(request: Request):
    body = request.json or {}
    project_id = body.get("project_id", "")
    idea = body.get("idea", "")
    if not project_id:
        return response.json({"error": "project_id required"}, status=400)
    base = project_manager.ensure_project(project_id)
    trend_step = await _run_extract_trend_context_if_trend_aware(
        project_id, body, tab="1"
    )
    profile = project_manager.read_json_dict(base / "user_profile.json")
    ctx = project_manager.read_json_dict(base / "context_plan.json")
    trends = project_manager.read_json_dict(base / "trend_context.json")
    platform = body.get("platform") or ctx.get("target_platform", "Instagram")
    adapt = platforms.adaptation_for(platform)

    system = """You output only valid JSON. Plan a small cartoon meme pack (no photos).
Each item needs an image_prompt for an illustrated/cartoon square asset, plus two caption lines for memegen."""
    user = f"""Idea: {idea}
User profile: {json.dumps(profile)}
Context: {json.dumps(ctx)}
Trend context: {json.dumps(trends)}
Platform adaptation: {json.dumps(adapt)}

Produce 4 to 6 memes. Schema:
{{
  "memes": [
    {{
      "title": "string",
      "image_prompt": "detailed cartoon / emoji-pack style, no photo, square composition",
      "top": "top line",
      "bottom": "bottom line"
    }}
  ]
}}"""

    try:
        plan = await asyncio.to_thread(
            gemini_service.generate_json_object, system, user
        )
    except Exception as e:
        logger.exception("cartoon plan")
        return response.json({"error": str(e)}, status=500)

    project_manager.write_json(base / "cartoon_plan.json", plan)
    project_manager.merge_json_file(
        base / "context_plan.json",
        {
            "selected_tab": "idea_to_meme",
            "target_platform": platform,
            "adaptation_strategy": json.dumps(adapt),
        },
    )

    # Keep only current-run cartoon outputs to avoid re-showing stale images.
    for old in (base / "cartoon_outputs").glob("base_*.png"):
        old.unlink(missing_ok=True)
    for old in (base / "cartoon_outputs").glob("meme_*.png"):
        old.unlink(missing_ok=True)

    run_tag = secrets.token_hex(4)
    memes_out: list[dict] = []
    for i, m in enumerate(plan.get("memes", [])[:8]):
        base_rel = f"cartoon_outputs/base_{run_tag}_{i:02d}.png"
        dest = project_manager.safe_public_path(base, *base_rel.split("/"))
        if dest is None:
            continue
        try:
            raw = await asyncio.to_thread(
                gemini_service.generate_image_bytes,
                m.get("image_prompt", "cute cartoon meme scene"),
            )
        except Exception as ex:
            logger.warning("Image gen failed: %s", ex)
            raw = fallback_image.placeholder_png(
                m.get("title", "Meme"), m.get("top", "")
            )
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)

        meme_rel = f"cartoon_outputs/meme_{run_tag}_{i:02d}.png"
        try:
            await memegen_bridge.save_meme_from_url(
                request,
                project_id,
                base_rel,
                [m.get("top", ""), m.get("bottom", "")],
                meme_rel,
            )
        except Exception as ex:
            logger.warning("Meme render failed: %s", ex)
            dest2 = project_manager.safe_public_path(base, *meme_rel.split("/"))
            if dest2:
                dest2.write_bytes(raw)

        file_url = request.app.url_for(
            "Studio.serve_file",
            project_id=project_id,
            path=meme_rel,
            _external=True,
            _scheme=request.scheme,
        )
        memes_out.append(
            {
                "title": m.get("title"),
                "top": m.get("top"),
                "bottom": m.get("bottom"),
                "preview_url": file_url,
                "download_path": f"/studio/files/{project_id}/{meme_rel}",
            }
        )

    out: dict = {
        "plan": plan,
        "memes": memes_out,
        "tool": "generateCartoonPack",
    }
    if trend_step is not None:
        out["extractTrendContext"] = trend_step
    return response.json(out)


@blueprint.post("/api/upload/anchor")
@openapi.exclude(True)
async def upload_anchor(request: Request):
    project_id = request.form.get("project_id", "") if request.form is not None else ""
    if not project_id:
        return response.json({"error": "project_id required"}, status=400)
    base = project_manager.ensure_project(project_id)
    upload = request.files.get("file") if request.files else None
    if not upload:
        return response.json({"error": "file required"}, status=400)
    ext = Path(upload.name).suffix.lower() or ".png"
    if ext not in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
        return response.json({"error": "unsupported type"}, status=400)
    rel = f"anchor_outputs/upload/anchor{ext}"
    dest = project_manager.safe_public_path(base, *rel.split("/"))
    if dest is None:
        return response.json({"error": "bad path"}, status=400)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(upload.body)
    return response.json({"path": rel})


@blueprint.post("/api/generate/anchor")
@openapi.exclude(True)
async def generate_anchor(request: Request):
    body = request.json or {}
    project_id = body.get("project_id", "")
    if not project_id:
        return response.json({"error": "project_id required"}, status=400)
    base = project_manager.ensure_project(project_id)
    trend_step = await _run_extract_trend_context_if_trend_aware(
        project_id, body, tab="2"
    )
    uploads = list((base / "anchor_outputs" / "upload").glob("anchor.*"))
    if not uploads:
        return response.json({"error": "Upload an anchor image first."}, status=400)
    anchor_path = uploads[0]
    rel_upload = f"anchor_outputs/upload/{anchor_path.name}"

    profile = project_manager.read_json_dict(base / "user_profile.json")
    ctx = project_manager.read_json_dict(base / "context_plan.json")
    trends = project_manager.read_json_dict(base / "trend_context.json")
    platform = body.get("platform") or ctx.get("target_platform", "group chat")
    adapt = platforms.adaptation_for(platform)
    stylize = body.get("stylize", False)
    guidance = body.get("guidance", "")

    if anchor_path.suffix.lower() == ".gif":
        im = Image.open(anchor_path)
        im.seek(0)
        buf = io.BytesIO()
        im.convert("RGB").save(buf, format="PNG")
        image_bytes = buf.getvalue()
        mime = "image/png"
    else:
        image_bytes = anchor_path.read_bytes()
        mime = "image/png"
        if anchor_path.suffix.lower() in {".jpg", ".jpeg"}:
            mime = "image/jpeg"
        elif anchor_path.suffix.lower() == ".webp":
            mime = "image/webp"

    bg_rel = rel_upload
    if stylize:
        try:
            styled = await asyncio.to_thread(
                gemini_service.stylize_anchor_bytes,
                image_bytes,
                mime,
                guidance or "Light stylization that keeps the subject recognizable.",
            )
            bg_rel = "anchor_outputs/stylized.png"
            dest = project_manager.safe_public_path(base, *bg_rel.split("/"))
            if dest:
                dest.write_bytes(styled)
        except Exception as e:
            logger.warning("stylize failed: %s", e)

    system = """You output JSON only. Plan personalized meme captions for memegen (top/bottom lines).
The background image is fixed (user's photo); do not invent a new character."""
    user = f"""Guidance: {guidance}
Profile: {json.dumps(profile)}
Context: {json.dumps(ctx)}
Trends: {json.dumps(trends)}
Platform adaptation: {json.dumps(adapt)}

Create 4 to 6 variations. Schema:
{{
  "memes": [{{ "title": "", "top": "", "bottom": "" }}]
}}"""

    try:
        plan = await asyncio.to_thread(
            gemini_service.generate_json_object, system, user
        )
    except Exception as e:
        return response.json({"error": str(e)}, status=500)

    project_manager.write_json(base / "anchor_plan.json", plan)
    project_manager.merge_json_file(
        base / "context_plan.json",
        {
            "selected_tab": "photo_to_meme",
            "target_platform": platform,
            "adaptation_strategy": json.dumps(adapt),
        },
    )

    # Keep anchor source uploads, but clear prior generated meme outputs.
    for old in (base / "anchor_outputs").glob("meme_*.png"):
        old.unlink(missing_ok=True)

    run_tag = secrets.token_hex(4)
    memes_out: list[dict] = []
    for i, m in enumerate(plan.get("memes", [])[:8]):
        meme_rel = f"anchor_outputs/meme_{run_tag}_{i:02d}.png"
        try:
            await memegen_bridge.save_meme_from_url(
                request,
                project_id,
                bg_rel,
                [m.get("top", ""), m.get("bottom", "")],
                meme_rel,
            )
        except Exception as ex:
            logger.warning("anchor meme failed: %s", ex)
        file_url = request.app.url_for(
            "Studio.serve_file",
            project_id=project_id,
            path=meme_rel,
            _external=True,
            _scheme=request.scheme,
        )
        memes_out.append(
            {
                "title": m.get("title"),
                "preview_url": file_url,
                "download_path": f"/studio/files/{project_id}/{meme_rel}",
            }
        )

    out: dict = {
        "plan": plan,
        "memes": memes_out,
        "background": bg_rel,
        "tool": "generateAnchorPack",
    }
    if trend_step is not None:
        out["extractTrendContext"] = trend_step
    return response.json(out)


@blueprint.post("/api/upload/video-input")
@openapi.exclude(True)
async def upload_video_input(request: Request):
    project_id = request.form.get("project_id", "") if request.form is not None else ""
    if not project_id:
        return response.json({"error": "project_id required"}, status=400)
    base = project_manager.ensure_project(project_id)
    upload = request.files.get("file") if request.files else None
    if not upload:
        return response.json({"error": "file required"}, status=400)
    ext = Path(upload.name).suffix.lower() or ".png"
    name = f"upload_{secrets.token_hex(8)}{ext}"
    rel = f"video_assets/uploads/{name}"
    dest = project_manager.safe_public_path(base, *rel.split("/"))
    if dest is None:
        return response.json({"error": "bad path"}, status=400)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(upload.body)
    return response.json({"path": rel})


async def generateEmojiVideo(request: Request):
    body = request.json or {}
    project_id = body.get("project_id", "")
    assets = body.get("assets", [])
    if not project_id:
        return response.json({"error": "project_id required"}, status=400)
    if not assets:
        return response.json({"error": "assets required"}, status=400)
    base = project_manager.ensure_project(project_id)
    trend_step = await _run_extract_trend_context_if_trend_aware(
        project_id, body, tab="3"
    )
    duration = float(body.get("duration_sec", 12))
    duration = max(10.0, min(15.0, duration))
    interaction_mode = bool(body.get("interaction_mode", True))
    ai_motion_mode = bool(body.get("ai_motion_mode", True))

    profile = project_manager.read_json_dict(base / "user_profile.json")
    ctx = project_manager.read_json_dict(base / "context_plan.json")
    trends = project_manager.read_json_dict(base / "trend_context.json")
    platform = body.get("platform") or ctx.get("target_platform", "TikTok")

    system = "You output JSON only."
    user = f"""Create a short vertical video plan (low motion).
Profile: {json.dumps(profile)}
Context: {json.dumps(ctx)}
Trends: {json.dumps(trends)}
Platform: {platform}
Assets (paths in project): {json.dumps(assets)}

Schema:
{{
  "storyboard": [
    {{"segment_index": 0, "asset": "path", "subtitle": "text", "seconds": 2.0, "note": "cut / zoom"}}
  ],
  "video_plan": {{
    "tone": "",
    "pacing": "",
    "caption_style": "subtitles or dialogue",
    "motion_notes": "cuts, zooms, timing only"
  }}
}}"""

    try:
        plans = await asyncio.to_thread(
            gemini_service.generate_json_object, system, user
        )
    except Exception as e:
        return response.json({"error": str(e)}, status=500)

    raw_sb = plans.get("storyboard")
    if isinstance(raw_sb, list):
        project_manager.write_json(base / "storyboard.json", {"segments": raw_sb})
    elif isinstance(raw_sb, dict):
        project_manager.write_json(base / "storyboard.json", raw_sb)
    else:
        project_manager.write_json(base / "storyboard.json", {"segments": []})

    vp = plans.get("video_plan")
    if isinstance(vp, dict):
        project_manager.write_json(base / "video_plan.json", vp)
    else:
        project_manager.write_json(
            base / "video_plan.json", {"notes": vp} if vp else {}
        )
    project_manager.merge_json_file(
        base / "context_plan.json",
        {"selected_tab": "meme_to_video", "target_platform": platform},
    )

    asset_map: dict[str, Path] = {}
    resolved: list[Path] = []
    for a in assets:
        p = project_manager.safe_public_path(base, *a.split("/"))
        if p and p.is_file():
            if p.suffix.lower() == ".gif":
                png = base / "video_assets" / f"{p.stem}_frame.png"
                try:
                    await asyncio.to_thread(video.gif_first_frame_to_png, p, png)
                    asset_map[a] = png
                    resolved.append(png)
                except Exception as ex:
                    logger.warning("gif frame: %s", ex)
            else:
                asset_map[a] = p
                resolved.append(p)

    if not resolved:
        return response.json({"error": "No valid asset files."}, status=400)

    storyboard_segments: list[dict] = []
    if isinstance(raw_sb, list):
        storyboard_segments = [s for s in raw_sb if isinstance(s, dict)]
    elif isinstance(raw_sb, dict):
        maybe = raw_sb.get("segments")
        if isinstance(maybe, list):
            storyboard_segments = [s for s in maybe if isinstance(s, dict)]

    storyboard_paths: list[Path] = []
    storyboard_durations: list[float] = []
    for seg in storyboard_segments:
        asset_rel = str(seg.get("asset", "") or "").strip()
        p = asset_map.get(asset_rel)
        if not p:
            continue
        try:
            sec = float(seg.get("seconds", 0) or 0)
        except (TypeError, ValueError):
            sec = 0.0
        if sec <= 0:
            continue
        storyboard_paths.append(p)
        storyboard_durations.append(sec)

    if storyboard_paths and storyboard_durations:
        resolved_for_video = storyboard_paths
        duration_args = {"segment_durations": storyboard_durations}
    else:
        resolved_for_video = resolved
        duration_args = {}

    if not video.ffmpeg_available():
        return response.json(
            {
                "error": (
                    "ffmpeg not available. Install system ffmpeg or run "
                    "`.venv/bin/python -m pip install imageio-ffmpeg`."
                )
            },
            status=500,
        )

    out_rel = "video_assets/final_meme_video.mp4"
    out_path = project_manager.safe_public_path(base, *out_rel.split("/"))
    if out_path is None:
        return response.json({"error": "bad output path"}, status=500)

    try:
        if interaction_mode and len(resolved_for_video) >= 2:
            a_path = resolved_for_video[0]
            b_path = resolved_for_video[1]
            if ai_motion_mode:
                scene_base = base / "video_assets" / "interaction_scene_base.png"
                await asyncio.to_thread(
                    video.compose_two_subject_base,
                    a_path,
                    b_path,
                    scene_base,
                )
                motion_system = "Output valid JSON only."
                motion_user = f"""Plan expressive motion beats for two people in one meme video scene.
Platform: {platform}
Context: {json.dumps(ctx)}
Profile: {json.dumps(profile)}
Trends: {json.dumps(trends)}

Return schema:
{{
  "beats": [
    {{"instruction": "short visual motion direction for both people"}}
  ]
}}

Rules:
- Focus on character movement (gesture, lean, react, look, timing).
- Keep identities recognizable.
- 6 to 8 beats max.
"""
                motion = await asyncio.to_thread(
                    gemini_service.generate_json_object, motion_system, motion_user
                )
                beats_raw = motion.get("beats", []) if isinstance(motion, dict) else []
                beat_instructions = [
                    str(b.get("instruction", "")).strip()
                    for b in beats_raw
                    if isinstance(b, dict)
                ]
                beat_instructions = [b for b in beat_instructions if b][:8]
                if not beat_instructions:
                    beat_instructions = [
                        "Both people subtly turn toward each other, preparing to react.",
                        "Left person starts talking with animated hand gesture; right person listens.",
                        "Right person reacts with surprise and leans forward; left person points.",
                        "Both laugh briefly, then settle into a final expressive pose.",
                    ]

                frames_dir = base / "video_assets" / "interaction_frames"
                frames_dir.mkdir(parents=True, exist_ok=True)
                for old in frames_dir.glob("frame_*.png"):
                    old.unlink(missing_ok=True)

                current_bytes = scene_base.read_bytes()
                frame_paths: list[Path] = []
                for i, beat in enumerate(beat_instructions):
                    edited = await asyncio.to_thread(
                        gemini_service.stylize_anchor_bytes,
                        current_bytes,
                        "image/png",
                        (
                            "Keep both real people recognizable and in the same scene. "
                            "Create clear character motion for this beat: "
                            f"{beat}"
                        ),
                    )
                    frame_path = frames_dir / f"frame_{i:03d}.png"
                    frame_path.write_bytes(edited)
                    frame_paths.append(frame_path)
                    current_bytes = edited

                await asyncio.to_thread(
                    video.build_video_from_frames,
                    frame_paths,
                    out_path,
                    total_duration=duration,
                )
                render_mode = "interaction_ai_motion"
            else:
                await asyncio.to_thread(
                    video.build_interaction_meme_video,
                    a_path,
                    b_path,
                    out_path,
                    total_duration=duration,
                )
                render_mode = "interaction_two_subject"
        else:
            await asyncio.to_thread(
                video.build_vertical_meme_video,
                resolved_for_video,
                out_path,
                total_duration=duration,
                **duration_args,
            )
            render_mode = "slideshow_zoom"
        shutil.copy2(out_path, base / "final_video.mp4")
    except Exception as e:
        logger.exception("video")
        return response.json({"error": str(e)}, status=500)

    vid_url = request.app.url_for(
        "Studio.serve_file",
        project_id=project_id,
        path=out_rel,
        _external=True,
        _scheme=request.scheme,
    )
    payload = {
        "storyboard": plans.get("storyboard"),
        "video_plan": plans.get("video_plan"),
        "video_url": vid_url,
        "download_path": f"/studio/files/{project_id}/{out_rel}",
        "download_path_root": f"/studio/files/{project_id}/final_video.mp4",
        "tool": "generateEmojiVideo",
        "render_mode": render_mode,
    }
    if trend_step is not None:
        payload["extractTrendContext"] = trend_step
    return response.json(payload)


@blueprint.post("/api/generate/video", name="studio_generate_video")
@openapi.exclude(True)
async def studio_generate_video_route(request: Request):
    return await generateEmojiVideo(request)


@blueprint.post("/api/generate/emoji-video", name="studio_generate_emoji_video")
@openapi.exclude(True)
async def studio_generate_emoji_video_route(request: Request):
    return await generateEmojiVideo(request)
