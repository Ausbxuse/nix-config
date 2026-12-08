"""A scripted OpenAI Responses API for a private `codex app-server` (tests only).

Each POST /v1/responses answers with the next scripted output item as SSE,
chosen by how many tool outputs the request already carries, so one turn runs:
a shell command, a new file, an edit, a failing command, then a final reply.
Writes each request's tool names to <log> for inspection. Never contacts anything.

    python3 -I mock_responses.py PORT_FILE LOG_FILE WORKDIR
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import sys
import time

PORT_FILE, LOG_FILE, WORKDIR = sys.argv[1:4]


def script(done):
    patch = ('*** Begin Patch\n*** Add File: notes.txt\n+first line\n+second line\n*** End Patch\n')
    steps = [
        {'type': 'function_call', 'name': 'exec_command', 'call_id': 'call_exec_1',
         'arguments': json.dumps({'cmd': 'echo hub-steps-fixture && ls', 'workdir': WORKDIR})},
        {'type': 'custom_tool_call', 'name': 'apply_patch', 'call_id': 'call_patch_1', 'input': patch},
        {'type': 'custom_tool_call', 'name': 'apply_patch', 'call_id': 'call_patch_2',
         'input': '*** Begin Patch\n*** Update File: README\n@@\n-fixture\n+fixture, edited\n+and a second line\n*** End Patch\n'},
        {'type': 'function_call', 'name': 'exec_command', 'call_id': 'call_exec_2',
         'arguments': json.dumps({'cmd': 'cat does-not-exist.txt', 'workdir': WORKDIR})},
    ]
    if done < len(steps):
        return steps[done]
    return {'type': 'message', 'role': 'assistant', 'id': 'msg_final',
            'content': [{'type': 'output_text', 'text': 'Fixture turn finished.'}]}


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def do_GET(self):
        body = json.dumps({'models': [], 'data': []}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get('Content-Length', '0'))
        raw = self.rfile.read(length)
        try:
            request = json.loads(raw)
        except ValueError:
            request = {}
        items = request.get('input') or []
        done = sum(1 for item in items if isinstance(item, dict) and item.get('type') in ('function_call_output', 'custom_tool_call_output'))
        with open(LOG_FILE, 'a') as log:
            log.write(json.dumps({'path': self.path, 'done': done,
                                  'tools': [tool.get('name') or tool.get('type') for tool in request.get('tools') or []]}) + '\n')
        if done == 0:
            time.sleep(1.5)  # time for an observer to join the turn before its first item
        item = script(done)
        rid = f'resp_{done}'
        events = [
            {'type': 'response.created', 'response': {'id': rid}},
            {'type': 'response.output_item.added', 'output_index': 0, 'item': item},
            {'type': 'response.output_item.done', 'output_index': 0, 'item': item},
            {'type': 'response.completed', 'response': {'id': rid, 'usage': {
                'input_tokens': 10, 'input_tokens_details': {'cached_tokens': 0}, 'output_tokens': 5,
                'output_tokens_details': {'reasoning_tokens': 0}, 'total_tokens': 15}}},
        ]
        body = ''.join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
with open(PORT_FILE, 'w') as file:
    file.write(str(server.server_port))
server.serve_forever()
