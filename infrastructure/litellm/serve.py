import os
import socket

import uvicorn


def main() -> None:
    for name in ("OPENROUTER_API_KEY", "LITELLM_MASTER_KEY"):
        if not os.getenv(name, "").strip():
            raise SystemExit(f"Set the runtime variable {name}.")

    server = uvicorn.Server(
        uvicorn.Config(
            "litellm.proxy.proxy_server:app",
            workers=1,
            log_level="critical",
            access_log=False,
            proxy_headers=False,
        )
    )
    # asyncio's IPv6 wildcard bind is IPv6-only. Supply a dual-stack socket.
    with socket.create_server(
        ("::", 4000), family=socket.AF_INET6, dualstack_ipv6=True
    ) as listener:
        server.run(sockets=[listener])
    if not server.started:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
