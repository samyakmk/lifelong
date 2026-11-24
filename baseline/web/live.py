import json
from hashlib import sha256

from flask import make_response, render_template, request

from .security import csrf_token


def render_live_page(template, state, **context):
    if request.method == "POST":
        return render_template(template, **context)

    payload = json.dumps((csrf_token(), state), default=dict, sort_keys=True)
    revision = sha256(payload.encode()).hexdigest()
    body = "" if request.method == "HEAD" else render_template(template, live_revision=revision, **context)
    response = make_response(body)
    response.headers["X-Lifelong-Revision"] = revision
    return response
