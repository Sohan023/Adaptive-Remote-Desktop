# Adaptive Remote Desktop

Project X is a Python desktop-sharing and remote-control prototype built for CSC-303 Computer Networks at IIT Roorkee. The host captures the screen and streams updates over TCP. The client displays the desktop and can send keyboard and mouse input when the host grants control.

## Run

Use Python 3.11 with Tkinter and a graphical desktop. In a virtual environment, install the dependencies on both computers.

```sh
python -m pip install -r requirements.txt
```

Run `python host.py` on the computer sharing its desktop and `python client.py` on the viewing computer. Start the host session, then enter the host address, port and session password in the client. The default port is 5000.

## Repository layout

| Path | Purpose |
| --- | --- |
| `host.py`, `client.py` | Desktop applications |
| `common.py`, `region_coder.py` | Shared session protocol, adaptation logic and region encoding |
| `tests/` | Unit tests and desktop loopback integration tests |
| `benchmarks/` | Synthetic screen workloads and the original benchmark results |
| [Project report](docs/project-report.pdf) | Architecture, protocol and evaluation |
| [Change history](docs/history/) | Development notes |

From the repository root, run the region encoder tests with `python -m unittest discover -s tests -p test_region.py`. Run the full suite with `python -m unittest discover -s tests` on a dedicated graphical desktop because the integration tests can send mouse and keyboard events.

Run `python -m benchmarks.benchmark --out local-results.txt` to benchmark the encoder. Results are written under `benchmarks/`.
