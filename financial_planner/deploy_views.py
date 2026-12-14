"""
Deploy from GitHub: a push to main calls POST /api/fp/deploy/ (header X-Deploy-Key),
which starts deploy.sh in the background (pull, install, migrate, reload). The
workflow then polls GET /api/fp/deploy/ until it finishes and shows whether it
worked, which commit is live and which database changes were applied.

Needs DEPLOY_KEY (20+ characters) in the server's .env and the same value as the
GitHub secret DEPLOY_KEY. Without it both return 404, as if they weren't there.
Only ever runs deploy.sh as it is in the repo: nothing from the request is used.
"""
import hmac
import os
import re
import subprocess
import time
from pathlib import Path

from django.conf import settings
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

REPO = Path(settings.BASE_DIR)
LOG = REPO.parent / "deploy.log"          # outside the repo, so git never sees it
STUCK_AFTER = 15 * 60                     # a deploy still "running" after this is treated as dead

# Only these lines go back to GitHub (its logs can be public): no data, just the outcome.
SHOWN = re.compile(r"^\s*(Applying .*|No migrations to apply\.|Operations to perform:|Deployed\..*|EXIT \d+"
                   r"|.*(Error|error:|fatal:|CONFLICT|Traceback).*)$")


def _allowed(request):
    key = os.environ.get("DEPLOY_KEY") or getattr(settings, "DEPLOY_KEY", "")
    given = request.headers.get("X-Deploy-Key", "")
    return bool(key) and len(key) >= 20 and hmac.compare_digest(key, given)


def _state():
    """(running, exit code or None, shown lines) from the last deploy's log."""
    if not LOG.exists():
        return False, None, []
    text = LOG.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"^EXIT (\d+)$", text, re.M)
    code = int(m.group(1)) if m else None
    running = code is None and time.time() - LOG.stat().st_mtime < STUCK_AFTER
    lines = [l.strip()[:300] for l in text.splitlines() if SHOWN.match(l)]
    return running, code, lines[-60:]


def _commit():
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO, capture_output=True, text=True,
                              timeout=10).stdout.strip()
    except Exception:
        return ""


class DeployView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        if not _allowed(request):
            return Response(status=status.HTTP_404_NOT_FOUND)
        running, _, _ = _state()
        if running:
            return Response({"started": False, "message": "A deploy is already running."},
                            status=status.HTTP_409_CONFLICT)
        with open(LOG, "w", encoding="utf-8") as log:
            subprocess.Popen(["bash", "-c", 'bash deploy.sh; echo "EXIT $?"'], cwd=REPO, stdout=log,
                             stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
        return Response({"started": True, "from_commit": _commit()}, status=status.HTTP_202_ACCEPTED)

    def get(self, request):
        if not _allowed(request):
            return Response(status=status.HTTP_404_NOT_FOUND)
        running, code, lines = _state()
        return Response({"running": running, "exit": code, "commit": _commit(), "lines": lines})
