"""给一次群助手调用提供唯一的群及该群的人格和检索能力。"""

from pathlib import Path

from . import postgres, tracking
from .agent import Agent
from .transport import DesktopTransport


def restrict(config, group):
    room = config.get("groups", {}).get(group)
    if not group or not room:
        return dict(config, groups={}, personas={})
    if config.get("transport") == "desktop":
        title = room.get("title")
        if not title or sum(r.get("title") == title for r in config["groups"].values()) != 1:
            raise PermissionError("无法唯一识别当前群")
    key = room.get("persona", config.get("default_persona"))
    return dict(config, groups={group: dict(room)}, personas={key: config["personas"][key]} if key else {})


def scoped_agent(
    home,
    group,
    config,
    reload_config,
    transport,
    *,
    trace=None,
    exclude_event=None,
    exclude_events=(),
    homepage_local=None,
    sender=None,
    allow_web=False,
    request=None,
):
    cfg = restrict(config, group)

    def current():
        return restrict(reload_config(), group)

    agent = None

    def check_binding(*, accept_result=False):
        if not accept_result and request is not None and request.changed.is_set():
            raise PermissionError("request_updated")
        # 和 Agent._compose 共用同一个配置读取入口。群、私有人格及发言人核验状态都必须一致。
        if (current() if agent is None else agent.reload_config()) != cfg:
            raise PermissionError("群设置已变更")
        if isinstance(transport, DesktopTransport):
            transport.check(group, cfg["groups"][group]["title"])

    from .harness.types import Services

    services = Services(check=check_binding, request=request)
    if not transport.simulated:
        from .autonomous import attach
        from . import web_mcp

        def public_search(query, *, news, timeout):
            check_binding()
            if request and request.budget:
                if request.budget.submitted:
                    raise PermissionError("duplicate_lookup")
                request.budget.submitted = True
            result = web_mcp.search(query, news=news, timeout=timeout)
            # 途中收到筛选条件也先收好已经出站的结果。它不能跨原问或群复用。
            check_binding(accept_result=True)
            return result

        if allow_web and exclude_event and sender:
            services.web_search = public_search
        attach(
            services,
            home,
            group,
            check_binding,
            exclude_event=exclude_event,
            exclude_events=exclude_events,
            homepage_local=homepage_local,
            sender=sender,
            title=cfg.get("groups", {}).get(group, {}).get("title"),
        )

    else:
        archive_path = Path(home).absolute() / "archive.sqlite3"
        if group and not postgres.active(archive_path) and archive_path.is_file() and not archive_path.is_symlink():
            from .autonomous import attach

            attach(
                services,
                home,
                group,
                check_binding,
                title=cfg.get("groups", {}).get(group, {}).get("title"),
            )
        else:
            from .autonomous import bind_models

            bind_models(services, check_binding)

    live = None

    def observe(event, data):
        nonlocal live
        if data.get("group_id") != group:
            raise PermissionError
        if trace is not None:
            trace.step(event, data)
        elif isinstance(transport, DesktopTransport):
            if event == "start":
                if live is not None:
                    try:
                        live.__exit__(None, None, None)
                    finally:
                        live = None
                live = tracking.Trace(home, group, "desktop", data["question"])
                live.__enter__()
            if live:
                close_now = event == "finish"
                try:
                    live.step(event, data)
                except Exception:
                    close_now = True
                    raise
                finally:
                    if close_now and live is not None:
                        try:
                            live.__exit__(None, None, None)
                        finally:
                            live = None

    agent = Agent(
        cfg,
        home / "secondary.sqlite3",
        services=services,
        transport=transport,
        reload_config=current,
        observe=observe,
        inbox_group=exclude_event[0] if exclude_event else homepage_local,
    )
    return agent
