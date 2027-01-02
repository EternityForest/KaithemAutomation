from __future__ import annotations

import datetime
import os
import time
from typing import TYPE_CHECKING

import quart
import quart.utils
import vignette
from mako.lookup import TemplateLookup
from tinytag import TinyTag

if TYPE_CHECKING:
    pass

from kaithem.api.decorator_tags import unauthenticated
from kaithem.api.web import render_html_file
from kaithem.src import fsutil, quart_app

from .. import directories, pages, util
from . import (
    core,
    groups,
    universes,
    web_api,  # noqa: F401
)

_Lookup = TemplateLookup(
    directories=[
        os.path.join(os.path.dirname(__file__), "html"),
        os.path.join(directories.htmldir, "makocomponents"),
    ]
)

get_template = _Lookup.get_template


@quart_app.app.route("/chandler/universe_info/<universe>")
def debug_universe_values(universe: str):
    pages.require("chandler_operator")
    u = universes.universes[universe]
    if u:
        return get_template("universe_status.html").render(universe=u)
    return "Universe not found"


@quart_app.app.route(
    "/chandler/label_image_update_callback/<path:path>", methods=["POST"]
)
async def label_update_callback(path: str):
    try:
        pages.require("system_admin")
    except PermissionError:
        return pages.loginredirect(pages.geturl())

    kwargs = dict(await quart.request.form)
    kwargs.update(quart.request.args)

    @quart.ctx.copy_current_request_context
    def f():
        path2 = path.split("/")

        if path2[0] == "cue":
            cue = groups.cues[path2[1]]
            cue.label_image = kwargs["resource"][len("media/") :]
            gr = cue.group()
            if gr:
                gr.board.pushCueMeta(path2[1], ["label_image"])
        elif path2[0] == "preset":
            preset = core.boards[path2[1]].fixture_presets[path2[2]]
            preset["label_image"] = kwargs["resource"][len("media/") :]
            core.boards[path2[1]].pushPreset(path2[2])
        elif path2[0] == "fixture":
            fixture = core.boards[path2[1]].fixture_assignments[path2[2]]
            fixture["label_image"] = kwargs["resource"][len("media/") :]
            core.boards[path2[1]].pushPreset(path2[2])
        return ""

    return await f()


html_dir = os.path.join(os.path.dirname(__file__), "html")

console_fn = os.path.join(html_dir, "editor.html")

schedule_fn = os.path.join(html_dir, "schedulemanager.html")


icon_types = {
    "png",
    "jpg",
    "jpeg",
    "avif",
    "webp",
    "svg",
    "gif",
    "heic",
    "heif",
    "tiff",
    "bmp",
    "ico",
}


def media_path_allowed(fn: str, extra_folders: list[str] | None = None) -> bool:
    """True if ``fn`` is inside a folder we may serve media from."""
    real = os.path.realpath(fn)
    roots = list(core.getSoundFolders(extra_folders))
    for board in core.boards.values():
        roots.extend(board.media_folders)
    for root in roots:
        try:
            real_root = os.path.realpath(root)
            if os.path.commonpath([real_root, real]) == real_root:
                return True
        except ValueError:
            continue
    return False


@quart_app.app.route("/chandler/file_thumbnail")
async def get_file_thumbnail():
    pages.require("chandler_operator")
    fn = quart.request.args["file"]

    if not media_path_allowed(fn):
        quart.abort(404)

    if fn.split(".")[-1] in icon_types:
        if os.path.isfile(fn):
            if os.path.getsize(fn) < 1024 * 32:
                return await quart.send_file(
                    fn
                )  # pragma: allow-unsafe-traversal -- fn/r already validated by media_path_allowed / resolve_media containment above

    try:
        t = vignette.get_thumbnail(fn)
    except Exception:
        t = None
    if t:
        return await quart.send_file(
            t
        )  # pragma: allow-unsafe-traversal -- thumbnail path from vignette.get_thumbnail of media-allowlisted fn
    return await quart.send_file(
        os.path.join(directories.datadir, "static/img/1x1.png")
    )


@unauthenticated
@quart_app.app.route("/chandler/static/<fn>")
async def static_file(fn: str):
    return await quart.send_file(
        fsutil.safe_join(os.path.dirname(__file__), "html", fn)
    )


@unauthenticated
@quart_app.app.route("/chandler/api/eval-cue-length")
def erd():
    # Evaluates an RRULE string from the query. No state, no files.
    # Marked public deliberately; see scripts/check_route_security.py.
    cuelen_str = quart.request.args["rule"]
    v = 0

    try:
        v = float(cuelen_str)
    except ValueError:
        pass

    if cuelen_str.startswith("@"):
        ref = datetime.datetime.now()
        selector = util.get_rrule_selector(cuelen_str[1:], ref)
        nextruntime = selector.after(ref, True)

        if nextruntime <= ref:
            nextruntime = selector.after(nextruntime, False)

        t2 = nextruntime.timestamp()

        nextruntime = t2

        v = nextruntime - time.time()

    v = time.time() + v
    t = datetime.datetime.fromtimestamp(v).strftime("%Y-%m-%d %H:%M:%S")

    return t


@quart_app.app.route("/chandler/WebMediaServer")
async def media():
    pages.require("chandler_operator")
    kwargs = quart.request.args

    @quart.ctx.copy_current_request_context
    def get_file() -> str | bytes:
        if "labelImg" in kwargs:
            pages.require("enumerate_endpoints")
            pages.require("chandler_operator")
            cue = groups.cues[kwargs["labelImg"]]

            label_image = cue.label_image
            grp = cue.group()

            if grp:
                return grp.resolve_media(label_image, cue)

        if "albumArt" in kwargs:
            pages.require("enumerate_endpoints")
            pages.require("chandler_operator")
            cue = groups.cues[kwargs["albumArt"]]

            sound = cue.sound
            if not sound:
                return ""
            grp = cue.group()

            if grp:
                sound = grp.resolve_media(sound, cue)

            if vignette:
                t = vignette.try_get_thumbnail(sound)
                if t:
                    return t

            soundMeta = TinyTag.get(sound, image=True)
            t = soundMeta.images.any
            if not t:
                return os.path.join(
                    directories.datadir,
                    "static",
                    "img",
                    "ai_default_album_art.jpg",
                )

            return t.data

        else:
            if kwargs.get("file") == "1x1.png":
                return os.path.join(directories.datadir, "static/img/1x1.png")

            grp = groups.groups.get(kwargs.get("group", "")) if "group" in kwargs else None
            if grp is not None:
                # Only what the group is playing on a screen, or the
                # active cue's migrated slide command.
                f = grp.media_interpreter.playing_path(kwargs["file"])
                slide = grp.cue.slide if grp.cue else ""
                if not f and slide and slide == kwargs["file"]:
                    f = grp.resolve_media(slide, grp.cue)
                # Imported cues play files from their provider's folder
                folders = [
                    p.dir
                    for p in grp._cue_provider_objects
                    if getattr(p, "dir", None)
                ]
                if not f or not media_path_allowed(f, folders):
                    quart.abort(404)
                return f
            # elif 'group' in kwargs and kwargs['file'] in groups.groups[kwargs['group']].musicVisualizations:
            #     return(kwargs['file'],name= os.path.basename(kwargs['file']))
            else:
                if "board" not in kwargs:
                    f = core.resolve_sound(kwargs["file"])
                    if not f or not media_path_allowed(f):
                        quart.abort(404)
                    return f

                else:
                    board = core.boards[kwargs["board"]]

                    f = core.resolve_sound(kwargs["file"], board.media_folders)
                    if not f or not media_path_allowed(f, board.media_folders):
                        quart.abort(404)
                    return f

        raise RuntimeError("No file could be found from specifiers")

    r = await get_file()
    if isinstance(r, str):
        return await quart_app.send_file_range(
            r
        )  # pragma: allow-unsafe-traversal -- fn/r already validated by media_path_allowed / resolve_media containment above
    elif isinstance(r, bytes):
        return r
    else:
        raise RuntimeError("???")


staticdir = os.path.join(directories.datadir, "static")


# This whole thing is more complicated than it seems like it should be,
# pretty much entirely to keep templates and static files in the same relative
# namespace
@unauthenticated
@quart_app.app.route("/chandler/<path:path>")
async def default(path: str):
    # Mixed handler: webmedia/static branches are public (safe_join contained);
    # template branch requires chandler_operator below.
    # Templates (no dot) need chandler_operator unless this is a webmedia
    # request; static files below the dot branch are safe_join-contained.
    if "." not in path.split("/")[-1] and "webmedia" not in path:
        try:
            pages.require("chandler_operator")
        except PermissionError:
            return pages.loginredirect(pages.geturl())

    # Use the dot to distinguish templates vs static files
    if "." not in path.split("/")[-1]:
        # Todo template rendering on the server should really be
        # gone
        if "webmedia" not in path:
            try:
                pages.require("chandler_operator")
            except PermissionError:
                return pages.loginredirect(pages.geturl())

        path = path.split("/")[0] + ".html"

        def f():
            if "webmedia" not in path:
                r = render_html_file(
                    os.path.join(  # pragma: allow-unsafe-traversal -- chandler template name is first segment only; operator-gated above non-webmedia
                        staticdir, "vite/kaithem/src/chandler/html", path
                    )
                )
            else:
                with (
                    open(  # pragma: allow-unsafe-traversal -- chandler template name is first segment only; operator-gated above non-webmedia
                        os.path.join(  # pragma: allow-unsafe-traversal -- chandler template name is first segment only; operator-gated above non-webmedia
                            staticdir, "vite/kaithem/src/chandler/html", path
                        )
                    ) as f
                ):
                    r = f.read()
            if isinstance(r, str):
                r = r.encode()
            return r

        r = await quart.utils.run_sync(f)()
        return quart.Response(r, mimetype="text/html")

    else:
        return await quart.send_file(
            fsutil.safe_join(os.path.dirname(__file__), "html", path)
        )


@unauthenticated
@quart_app.app.route("/chandler/static/<path:file>")
async def static_chandler_a(file):
    return await quart.send_file(
        fsutil.safe_join(os.path.dirname(__file__), "html", file)
    )


@unauthenticated
@quart_app.app.route("/chandler/static/<version>/<path:file>")
async def static_chandler_files_dummy_version(version, file):
    return await quart.send_file(
        fsutil.safe_join(os.path.dirname(__file__), "html", file)
    )
