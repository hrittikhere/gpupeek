"""Loopback-only DCGM example. Run this script alongside GPUpeek to try direct mode."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def example(node):
    utilization = ((92, 83, 0, 0), (74, 69, 87, 71), (0, 59, 0, 0))[node]
    lines = []
    for gpu, percent in enumerate(utilization):
        labels = (
            f'gpu="{gpu}",Hostname="compute-{node + 1}",modelName="NVIDIA H100",'
            f'UUID="GPU-example-{node}-{gpu}"'
        )
        if percent:
            labels += f',namespace="demo",pod="train-{node + 1}",container="worker",pod_uid="example-{node}"'
        fields = {
            "GPU_UTIL": percent,
            "FB_USED": int((8 + percent * 0.55) * 1024) if percent else 64,
            "FB_TOTAL": 80 * 1024,
            "GPU_TEMP": 30 + percent // 3,
            "POWER_USAGE": 65 + percent * 5,
            "NVLINK_THROUGHPUT_BYTES_PER_SECOND": percent * 750_000_000,
        }
        lines.extend(f"DCGM_FI_DEV_{k}{{{labels}}} {v}" for k, v in fields.items())
    return ("\n".join(lines) + "\n").encode()


def exporter(port=0, node=0):
    data = example(node)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/metrics":
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", default=9400, type=int)
    args = parser.parse_args()
    with exporter(args.port) as httpd:
        print(f"Fictional DCGM metrics at http://127.0.0.1:{httpd.server_port}/metrics", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
