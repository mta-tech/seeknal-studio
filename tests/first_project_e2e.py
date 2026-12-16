"""The first minutes in a new, empty project, in a real browser.

Run by hand, like studio_v1_e2e.py: trust, the empty graph, the first drafts,
the New draft form, selecting all text and where a new node is placed.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile

import studio_v1_e2e as studio

ROOT = Path(__file__).resolve().parents[1]
TEXT = "document.querySelector('%s').textContent"


def seen(source: str, accept, label: str, timeout: float = 90):
    return studio.wait_for(lambda: studio.browser_eval(source), accept, timeout=timeout, label=label)


def create_draft(name: str, button: str) -> None:
    studio.browser(["click", button])
    seen("document.querySelector('#new-draft-type').options.length", bool, "draft form")
    form = studio.browser_eval(
        "({name:document.querySelector('#new-draft-name').value,description:document.querySelector('#new-draft-description').value,"
        "python:document.querySelector('#new-draft-python').checked,deps:document.querySelector('#new-draft-deps').value})")
    studio.assert_that(form == {"name": "", "description": "", "python": False, "deps": ""}, "the form kept old text", form)
    studio.browser(["fill", "#new-draft-name", name])
    studio.browser(["fill", "#new-draft-description", f"About {name}"])
    studio.browser(["click", "#new-draft-submit"])
    seen("document.querySelector('#explorer-drafts').textContent",
         lambda value: name in value, f"draft {name} in the list")
    # Studio opens it by itself.
    seen(TEXT % "#status-message", lambda value: value.startswith("Generated ") and name in value, f"draft {name} opened")


def scenario(scratch: Path, shots: list[str]) -> None:
    project, home = scratch / "fresh", scratch / "home"
    project.mkdir()
    home.mkdir()
    (project / "seeknal_project.yml").write_text("name: fresh\nversion: 1.0.0\n")
    port, log_path = studio.free_port(), scratch / "launcher.log"
    studio.BASE = f"http://127.0.0.1:{port}"
    launcher = None
    try:
        with log_path.open("w") as log:
            launcher = subprocess.Popen(
                [sys.executable, str(ROOT / "launch.py"), "--browser", "--project", str(project), "--port", str(port)],
                cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, text=True, start_new_session=True,
                env={"PATH": os.environ["PATH"], "HOME": str(home), "TMPDIR": os.environ.get("TMPDIR", "/tmp"), "BROWSER": "/usr/bin/true",
                     "PYTHONUNBUFFERED": "1", "SEEKNAL_STUDIO_AGENT_MODE": "external",
                     "SEEKNAL_STUDIO_PROJECTS_FILE": str(scratch / "projects.json")},
            )
        link = studio.wait_for(lambda: studio.read_access_link(log_path.read_text(errors="replace")), bool, timeout=120, label="link")
        studio.ACCESS.clear()
        studio.ACCESS[studio.TOKEN_HEADER] = studio.link_secret(link)
        studio.browser(["set", "viewport", "1584", "992"])
        studio.browser(["open", link])
        seen("document.querySelector('#trust-dialog').open && !document.querySelector('#trust-yes').disabled", bool, "trust question")
        studio.browser(["click", "#trust-yes"])
        seen(TEXT % "#status-message", lambda value: value == "Seeknal Studio ready", "status after trusting")
        empty = studio.browser_eval(TEXT % "#graph-nodes")
        studio.assert_that("no pipeline nodes yet" in empty and "Traceback" not in empty, "empty project", empty)
        if shots:
            studio.browser(["screenshot", shots[0]])

        create_draft("first_orders", "#first-node")
        if len(shots) > 1:
            studio.browser(["screenshot", shots[1]])
        create_draft("second_orders", "#draft-editor")

        selected = studio.browser_eval(
            "(()=>{const result={};for(const [id,value] of [['#global-search','abc'],['#repl-editor','SELECT 1']]){const e=document.querySelector(id);"
            "e.value=value;e.dispatchEvent(new KeyboardEvent('keydown',{key:'a',metaKey:true,bubbles:true,cancelable:true}));"
            "result[id]=e.value.slice(e.selectionStart,e.selectionEnd);e.value=''}return result})()")
        studio.assert_that(selected == {"#global-search": "abc", "#repl-editor": "SELECT 1"}, "Cmd+A", selected)

        # Nodes that arrive one at a time, next to nodes that already have a place.
        folder = project / "seeknal" / "transforms"
        folder.mkdir(parents=True)
        for count in range(1, 7):
            (folder / f"step_{count}.yml").write_text(f"kind: transform\nname: step_{count}\ntransform: SELECT {count} AS id\ninputs: []\n")
            # Half of them arrive while the editor covers the graph.
            for view, wanted in (("yaml", count % 2 == 0), ("graph", True)):
                if wanted:
                    studio.browser_eval(f"(async()=>{{setMainView('{view}');await refreshWorkspaceState();return true}})()")
            boxes = studio.browser_eval(
                "[...document.querySelectorAll('.graph-node')].map(node=>({id:node.dataset.nodeId,x:node.offsetLeft-node.offsetWidth/2,"
                "y:node.offsetTop-node.offsetHeight/2,w:node.offsetWidth,h:node.offsetHeight}))")
            studio.assert_that(len(boxes) == count, "nodes in the graph", boxes)
            studio.assert_that(all(box["w"] > 0 for box in boxes), "the graph is not visible", boxes)
            for index, one in enumerate(boxes):
                for other in boxes[index + 1:]:
                    apart = abs(one["x"] - other["x"]) >= one["w"] or abs(one["y"] - other["y"]) >= one["h"]
                    studio.assert_that(apart, "two nodes overlap", [one, other])
        facts = studio.browser_eval(TEXT % ".workspace-facts")
        studio.assert_that("6 nodes" in facts, "the panel shows an old count", facts)
        if len(shots) > 2:
            studio.browser(["screenshot", shots[2]])
    finally:
        subprocess.run(["agent-browser", "--session", studio.SESSION, "close"], capture_output=True, timeout=30, check=False)
        if launcher is not None and launcher.poll() is None:
            os.killpg(launcher.pid, signal.SIGTERM)
            launcher.wait(timeout=30)
    print(json.dumps({"first project": "passed"}))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="seeknal-studio-first-") as temporary:
        scenario(Path(temporary).resolve(), sys.argv[1:])
