#!/usr/bin/env python3
import json, os, subprocess, sys, threading, tempfile
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

try: from dotenv import load_dotenv; load_dotenv()
except: pass

PORT = int(os.environ.get("GEMINI_BRIDGE_PORT", "9843"))
TOKEN = os.environ.get("GEMINI_BRIDGE_TOKEN", "")

class BridgeHandler(BaseHTTPRequestHandler):
    def do_GET(self): 
        if self.path == "/health":
            self._respond(200, {"status": "ok", "gemini": "0.3.0"})
        else:
            self._respond(200, {"status": "ok"})
            
    def do_POST(self):
        if self.path != "/execute" or not self._check_auth(): 
            return self._respond(401, {"error": "unauthorized"})
        
        data = self._read_json()
        cmd, cwd, timeout = data.get("cmd", []), data.get("cwd"), data.get("timeout", 0)
        
        # Temp files to avoid Windows Pipe/Encoding issues
        out_p = tempfile.mktemp(); err_p = tempfile.mktemp()
        
        try:
            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUTF8"] = "1"
            
            # Ensure cwd is None if empty or invalid
            actual_cwd = cwd if cwd and os.path.isdir(cwd) else None
            
            # Use shell=True for better .cmd handling on Windows
            cmd_str = ' '.join(f'"{c}"' if ' ' in c or '^' in c or '&' in c else c for c in cmd)
            
            with open(out_p, "w", encoding="utf-8") as out_f, open(err_p, "w", encoding="utf-8") as err_f:
                subprocess.run(cmd_str, shell=True, cwd=actual_cwd, env=env, timeout=timeout if timeout > 0 else None, stdout=out_f, stderr=err_f)
            
            def read_and_clean(p):
                if not os.path.exists(p): return ""
                try:
                    with open(p, "r", encoding="utf-8", errors="replace") as f:
                        return f.read().strip()
                except:
                    return ""

            self._respond(200, {
                "stdout": read_and_clean(out_p), 
                "stderr": read_and_clean(err_p),
                "returncode": 0
            })
        except subprocess.TimeoutExpired:
            self._respond(408, {"error": "timeout"})
        except Exception as e: 
            self._respond(500, {"error": str(e)})
        finally:
            for p in [out_p, err_p]:
                try: os.unlink(p)
                except: pass

    def _check_auth(self):
        return not TOKEN or self.headers.get("Authorization", "") == f"Bearer {TOKEN}"
    def _read_json(self):
        try: return json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        except: return {}
    def _respond(self, code, data):
        body = json.dumps(data, ensure_ascii=False).encode('utf-8')
        self.send_response(code); self.send_header("Content-Type", "application/json; charset=utf-8"); self.end_headers(); self.wfile.write(body)

if __name__ == "__main__":
    print(f"Gemini Bridge v1.8 on port {PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), BridgeHandler).serve_forever()
