"""Code Factory live gateway (contracts 1.9.0).

A task whose agent left a web app running (``cf-live``) keeps its sandbox, and the worker gives the app a link:
``https://<token>.<live domain>/``. This gateway answers every host under that domain. It finds the task by the
token in the host name and proxies HTTP and WebSockets (a dev server's live reload) to the sandbox's live port.

It only reads the task store (and moves a live app's ``expires_at`` forward when it is used). It never touches a
sandbox: the worker starts and stops them.
"""

from codefactory.live.app import LiveGateway, create_app, parse_live_host

__all__ = ["LiveGateway", "create_app", "parse_live_host"]
