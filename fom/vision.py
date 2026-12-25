"""Local image bridge for Freehand 0.1.6 on native Windows, which lacks `freehand acp`."""

import base64, importlib.util, json, os, sys
from pathlib import Path


def emit(type, **kw):
    print(json.dumps(dict(type=type, **kw), ensure_ascii=False), flush=True)


def load_runtime():
    # Only import freehand itself. Never append its DLL directory or the project to sys.path.
    root = (
        Path(os.environ.get("LOCALAPPDATA", ""))
        / "Programs/freehand-desktop/resources/freehand/_internal/freehand"
    )
    if root.is_absolute() and (root / "__init__.py").is_file():
        spec = importlib.util.spec_from_file_location(
            "freehand", root / "__init__.py", submodule_search_locations=[str(root)]
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules["freehand"] = module
        spec.loader.exec_module(module)
    from freehand import session, hooks
    from freehand.runtime.agent import Agent, image_part

    session.own_command = lambda: "freehand"
    return session, hooks, Agent, image_part


def observer(kind, data):
    if kind == "stream" and data.get("event") == "response.output_text.delta":
        emit("text", delta=data["data"].get("delta", ""))
    elif kind in ("tool_start", "tool_end"):
        emit(
            kind,
            name=data.get("name"),
            args=data.get("args", {}),
            result=str(data.get("result", ""))[:4096],
        )
    elif kind in ("model_call", "retry", "transport_fallback"):
        emit(kind, turn=data.get("turn"))


def vision_input(encoded, metadata):
    import io
    from PIL import Image

    data = base64.b64decode(encoded, validate=True)
    with Image.open(io.BytesIO(data)) as im:
        desc = f"原图 {im.width}×{im.height}"
        if im.width * im.height <= 4_000_000 and not getattr(im, "is_animated", False):
            extrema = im.convert("RGBA").getextrema()
            if all(a == b for a, b in extrema) and extrema[3][0] == 255:
                desc += (
                    f"，本地像素测量：全图纯色 RGB{tuple(a for a, b in extrema[:3])}"
                )
        metadata.append(desc)
        if max(im.size) >= 256:
            return data
        scale = 384 / max(im.size)
        with io.BytesIO() as out:
            im.convert("RGBA").resize(
                tuple(max(1, round(n * scale)) for n in im.size),
                Image.Resampling.NEAREST,
            ).save(out, "PNG")
            return out.getvalue()


def main():
    sys.stdout.reconfigure(encoding="utf8")
    sys.stdin.reconfigure(encoding="utf8")
    try:
        session, hooks, Agent, image_part = load_runtime()
        req = json.load(sys.stdin)
        cwd = Path.cwd().resolve()
        overrides = req["overrides"]
        sid = req.get("resume")
        metadata = []
        images = [image_part(vision_input(i["data"], metadata)) for i in req["images"]]
        if not images or not all(images):
            raise ValueError("图片无效或格式不支持")
        if sid:
            d = session.find(sid)
            if (
                not d
                or Path(
                    json.loads((d / "config.json").read_text(encoding="utf8"))[
                        "workdir"
                    ]
                ).resolve()
                != cwd
            ):
                raise ValueError("会话不属于当前项目")
        else:
            d = session.create(cwd, interactive=False, overrides=overrides)
        a = Agent(d)
        a.log_to_stderr = False
        hooks.attach(a, d, cwd)
        a.observer = observer
        a.start()
        emit("session", id=d.name)
        problem = session.credentials_problem(a.cfg)
        if problem:
            raise ValueError(problem)
        text = (
            req["prompt"]
            + "\n"
            + "\n".join(f"图片 {n + 1} · {d}" for n, d in enumerate(metadata))
        )
        if not sid:
            text = session.context_block(cwd, project=session.trust(cwd) is True) + text
        status, summary = a.submit(text, images=images, interactive=False)
        emit(
            "result",
            summary=summary,
            status=status,
            model=a.cfg.get("model"),
            usage={
                k: a.meta.get(k)
                for k in (
                    "model_calls",
                    "tool_calls",
                    "input_tokens",
                    "cached_tokens",
                    "cache_write_tokens",
                    "output_tokens",
                    "cost_usd",
                )
            },
        )
        return int(status not in ("done", "replied"))
    except Exception as exc:
        emit("result", status="error", summary="图片提交失败：" + str(exc)[:400])
        return 1


if __name__ == "__main__":
    sys.exit(main())
