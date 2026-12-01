<p align="center">
  <img src="insthub/insthub.svg" width="96" alt="insthub">
</p>

<h1 align="center">insthub</h1>

<p align="center">
  <b>Share your lab instruments between experiment scripts, notebooks, live plots and AI agents,<br>
  all at the same time, without them getting in each other's way.</b>
</p>

<p align="center">
  <a href="#the-idea">The idea</a> ·
  <a href="#install">Install</a> ·
  <a href="#try-it-without-hardware">Try it</a> ·
  <a href="#your-driver-as-it-is">Your driver</a> ·
  <a href="#services-and-the-command-line">Services</a> ·
  <a href="#several-computers">Several computers</a> ·
  <a href="#the-window">The window</a> ·
  <a href="#ai-agents">AI agents</a> ·
  <a href="#documentation">Documentation</a>
</p>

<!-- docs/images/screenshots.py takes ui-demo.png from the window itself; run it again after you change the window. -->
<img src="docs/images/ui-demo.png" width="100%"
     alt="The insthub window on a lab PC: its instruments, grouped by the server that holds each, with whether each is connected and a preview of its last trace">

An oscilloscope, a signal generator or a camera can talk to only one program at
a time. With insthub, one small program, a **server**, holds the connection to
each instrument, and every other program asks it. Your experiment script, a
notebook, a live plot and an AI agent can then all use the same instrument at
once, and their commands never get mixed up on the way. Servers run in the
background as services, starting at login and restarting after a crash, so
the instruments are ready whenever a program, or an AI agent, asks.

## The idea

A serial port, a GPIB address or an instrument's network port is a single
conversation. If two programs talk on it at once, their commands get mixed up
and each reads the other's reply. Some instruments refuse a second connection
outright, and some get stuck until they are reset.

So insthub gives each instrument **one owner**: a server, on a computer that
reaches the instrument (over USB, GPIB or the network), opens it once and
keeps it open. Every other program asks the server.

<img src="docs/images/how-it-works.svg" width="100%"
     alt="Animated: an AI agent in Claude Code is asked to set signalgen0 to a 1 kHz sine of 5 Vpp and measure it on scope0. Each call goes to a lab PC running an insthub service per instrument, out to the instrument and back; the generator's output reaches the scope through a BNC cable, and the scope's service streams its trace to a live viewer. An experiment script uses the same instruments.">

Each server takes the programs' requests in turn, so its instrument gets one
at a time, and it reads each new trace once and shares it with every program
watching. One computer can run several servers, each in the Python its
drivers need. Every instrument has a line of its own, so a scope that waits five seconds for
a trigger does not hold up the generator. Your driver runs on one thread and
needs no locks. If it raises an error, the program that made the call gets
the same exception. If the instrument stops answering, the server opens it
again on the next call. A program that crashes takes only itself down: the
server drops its connection, and the instrument and the other programs carry
on.

**What insthub does not decide for you.** Each call is carried out whole,
but a sequence of calls is not reserved. If your script sets a frequency and
then measures, another program's call can land in between. When steps must
not be split, write them as one command of the device; a command runs as one
unit on the device's thread. To work on an instrument by hand, **Pause** it,
and every program is refused until you resume it.

[How insthub works](docs/architecture.md) explains all of this in detail: what
happens during a call and a stream, and what happens when things break.

## Install

You need Python 3.11 or later.

Into the environment that has your instruments' drivers, because that is
where their servers run:

```bash
pip install "insthub @ git+https://github.com/tim4431/insthub"
```

That needs only `numpy` and `msgpack`. insthub is not on PyPI: pip installs
it from this repository, the newest commit of `main`. A driver package of your
own names it the same way in its `pyproject.toml`, so that installing the
driver brings insthub too ([how](docs/running-servers.md#a-driver-package)).

Then, once, the `insthub` command for yourself, in every folder: for the
window, the command line and AI agents. The extras add Qt for the window and
live plots, and Pygments for the colours of its code (`gui`), and matplotlib
for the plots agents get (`mcp`):

```bash
uv tool install "insthub[gui,mcp] @ git+https://github.com/tim4431/insthub"    # or, from a checkout you work on:
uv tool install --editable "/path/to/insthub[gui,mcp]"
```

A server that shows a window of its own (see `examples/04_server_with_gui.py`)
needs the `gui` extra in its environment too.
[The insthub command for yourself](docs/running-servers.md#the-insthub-command-for-yourself)
explains why there are two installs.

## Try it without hardware

```bash
insthub sim                          # terminal 1: a simulated scope, generator, camera and spectrum analyzer
insthub gui                          # terminal 2: every device as a tile
```

The command line works on the same instruments, at the same time:

```bash
insthub list                         # what is running
insthub call scope measure VPP
insthub set synth frequency 2500
insthub watch scope ch1              # the live trace, as text
insthub view scope                   # the live trace, as a plot
python examples/03_experiment.py    # a script that uses several at once
insthub run examples/sim_recipes.py:cw mhz=2500    # a recipe: the synth's output on at 2500 MHz
```

## Your driver, as it is

You do not rewrite your driver for insthub. Say you have this one, which
knows nothing about insthub:

```python
# ~/Code/mydriver/mydriver.py
import pyvisa

class PowerSupply:
    """A bench power supply, over VISA."""

    def __init__(self, address):
        self.inst = pyvisa.ResourceManager().open_resource(address)

    def set_voltage(self, volts: float):
        """Set the output voltage, in volts."""
        self.inst.write(f"VOLT {volts}")

    def output(self, on: bool):
        """Switch the output on or off."""
        self.inst.write(f"OUTP {'ON' if on else 'OFF'}")

    def measure_current(self) -> float:
        """The output current, in amps."""
        return float(self.inst.query("MEAS:CURR?"))

    def close(self):
        self.inst.close()
```

Describe it in a config file, `lab.toml`. Four lines are enough; the rest is
optional:

```toml
[devices.psu]                                # the name every program will use
driver = "mydriver:PowerSupply"              # your class, unchanged
path = "~/Code/mydriver"                     # the folder of mydriver.py
address = "TCPIP::192.168.1.30::INSTR"       # passed to PowerSupply(address=...)

# optional
meta = { "set_voltage.volts" = { unit = "V", min = 0, max = 30 } }   # shown in the window, read by agents
dangerous = ["output"]                       # the window asks first; agents need a separate tool
poll = { measure_current = 1.0 }             # read every second, so it gets a live plot
link_errors = ["pyvisa.errors:VisaIOError"]  # these mean the link broke: open it again
```

Check it, try it, then keep it running as a service:

```bash
insthub check lab.toml --import      # misspelled keys, missing arguments: before anything runs
insthub serve lab.toml               # try it in this terminal (Ctrl-C stops it)
insthub service install lab.toml     # then for good: starts at login, restarts after a crash
```

Now every program reaches the supply by name, and it reads like the driver
did:

```python
import insthub

psu = insthub.device("psu")
psu.set_voltage(5)
psu.output(True)
print(psu.measure_current())
```

Every public method of the class became a command, with its docstring, and
after a link error the driver object is made again. You do not have to write
the file yourself. In `insthub gui`, **Add → New server...** writes it,
reading the arguments your driver takes from its source, and **Add → Keep a
server running...** installs the service. [Adding an instrument](docs/adding-a-device.md)
explains every key, and [running servers](docs/running-servers.md) the services.

**Or let an AI agent do it.** Paste this into Claude Code, or another coding
agent, in your driver's folder:

```text
Make my instrument driver usable through insthub (https://github.com/tim4431/insthub),
without changing the driver itself.

1. Read https://github.com/tim4431/insthub/blob/main/docs/adding-a-device.md, then my
   driver: <the driver file>.
2. Write lab.toml next to it, with one [devices.NAME] table: driver = "module:Class",
   path, and the constructor's arguments. Ask me for any address or port you cannot find.
3. Add what the docstrings and the instrument's manual say:
   - meta: units, limits and choices of properties and of command parameters
   - dangerous: commands and settable properties that can harm the instrument, the
     sample or a person (outputs, high voltage, lasers, motion)
   - link_errors: the exceptions its communication library raises when the link breaks
   - exclude: low-level methods nobody should call directly, such as a raw write or query
4. Run `insthub check lab.toml --import` and fix everything it reports.
5. Start `insthub serve lab.toml` in the background, then try it with
   `insthub info NAME` and one read-only `insthub call`. Run nothing marked dangerous.
6. Tell me what you exposed, what you marked dangerous, and why.
```

**Or write a device of its own**, when there is no driver yet, or you want
live data:

```python
import insthub

class Thermometer(insthub.Device):
    def open(self):                          # connect to the instrument here
        self.offset = 0.0

    @insthub.command
    def read(self) -> float:
        """Temperature in kelvin."""
        return 293.15 + self.offset

    @insthub.periodic(1.0)                    # once a second, by itself
    def _poll(self):
        self.publish("temperature", self.read())

insthub.serve(Thermometer("thermo"))
```

```python
import insthub                               # from any other program

thermo = insthub.device("thermo")
future = thermo.read.future()                # ask, and collect the answer later
for frame in thermo.subscribe("temperature"):
    print(frame.data)                        # arrives by itself, once a second
```

## Services and the command line

<img src="docs/images/services.svg" width="100%"
     alt="insthub service install turns a server's config file into a background service that starts at login and restarts after a crash; the insthub command then operates the instruments from any terminal.">

`insthub service install` turns a server's config file into a background
service. It starts when you log in, restarts 5 seconds after a crash (but
gives up after 5 starts in 5 minutes, instead of restarting all day), and
keeps its log. After you change a driver, `insthub service update` restarts
the services that run older code. Services need Linux with systemd. On
Windows and macOS the window keeps servers running instead: it starts the
ones you choose each time it opens, and it can start at login ([servers that
start with the window](docs/running-servers.md#servers-that-start-with-the-window)).

From then on, any terminal can use the instruments:

```bash
insthub list                       # every server and device, and whether it is connected
insthub info rigol                 # its commands and properties, with units and docstrings
insthub call rigol measure VPP     # run a command
insthub watch rigol ch1            # its live trace, as text (insthub view rigol: as a plot)
insthub pause rigol                # hands off for every program, until insthub resume rigol
insthub logs scopes                # what the server logged, from any computer
```

[Running servers](docs/running-servers.md) explains the services, and
`insthub --help` lists every command.

## Several computers

Each computer runs a server for the instruments plugged into it. To let other
computers reach a server, give it a port in its config file:

```toml
[server]
tcp = "0.0.0.0:8765"
```

On the computers that use it, list each server once, in
`~/.config/insthub/devices.toml`:

```toml
[servers]
optics = "tcp://10.0.0.21:8765"
rf = "tcp://10.0.0.22:8765"
```

From then on, `insthub.device("synth")` finds the synth wherever it is:
insthub asks the listed servers which devices they have. Programs on a
server's own computer need no list at all, and one `devices.toml` can serve
the whole lab. The window, `insthub list` and AI agents show the listed
servers too, and say which ones do not answer.

There is no password and no encryption, so open a port only on a network you
trust. More in
[reaching a server from another computer](docs/running-servers.md#reaching-a-server-from-another-computer).

## The window

`insthub gui` shows the instruments of this computer, and of other computers
you list. Click a device to read and set its properties, run its commands,
open live plots, see who is watching it, or pause it while you use it by hand.

- **Devices**: every instrument as a tile, with whether it is connected (and
  if not, why) and a live preview of its trace, image or reading.
- **Servers**: start, stop and restart them, read their logs, choose whether
  each starts at login or with the window, edit their config, and see which
  programs are connected and which servers run older code than their folders
  hold.
- **Recipes**: your saved snippets, each with **Run**, **Stop** and its code,
  which you edit in place with your devices' commands offered as you type.
- **Add**: set up a new server by picking drivers, keep one running in the
  background, or add the devices of another computer.

The window is an ordinary client: it never waits for an instrument, and
closing it leaves your servers running. Opening it starts those you chose to
start with it. Closed, it keeps
watching from the tray and tells you when something breaks. More in
[the guide](docs/guide.md#the-manager-window).

## AI agents

```bash
claude mcp add --scope user insthub -- insthub mcp     # with the insthub command installed for yourself
```

Claude Code, or any agent that speaks MCP, then has eight tools that work for
every instrument: list them, read their documentation, call commands, set
properties, take live traces and run your recipes. Each device describes
itself, so the agent reads your docstrings, the units and limits you gave and
what is dangerous, instead of guessing. And since the servers run as
services, the instruments are there whenever it asks, with no terminal to keep
open.

To the server, an agent is one more client: it waits in line like everyone
else, and the window lists it while it is connected. What a device marks
dangerous needs a separate tool, `call_dangerous`, so you can let the agent
use everything else without being asked. The **AI agents** page of the window
does this setup with a click. See [AI agents](docs/agents.md).

## More of what it does

- **Fast.** A call takes about 12 microseconds, and arrays move at about
  10 GB/s, sent straight from memory. Any call can also return at once and
  deliver its result later, so one script can drive several instruments at
  the same time. ([numbers](docs/architecture.md#how-fast-it-is))
- **Nothing else to run.** There is no central service: each server stands
  alone, and programs find it by name. insthub knows nothing about any
  particular instrument.
- **Devices say what they take.** A setting can carry its unit, limits and
  choices, and a command can be marked dangerous. The window shows a spin box
  with the unit and asks before anything dangerous, and agents read the
  units. A simulator says so, and is marked SIM everywhere.
  ([guide](docs/guide.md#saying-more-about-values-and-what-is-dangerous))
- **Recipes.** Keep the snippets you run again and again as Python functions,
  and run them by name: from the window, with `insthub run square freq=2e3`,
  or by asking an agent. Run that way, each is checked against its devices
  first, so a misspelled command stops it before anything runs.
  ([guide](docs/guide.md#recipes))
- **Extensions.** An instrument's project offers its devices, and windows of
  its own for them, with one small file, `insthub-extension.toml`.
  [`examples/extension`](examples/extension) is a complete one to copy.
  ([guide](docs/guide.md#extensions))
- **Looked after.** `insthub logs SERVER` shows what any server logged, from
  any computer. After you edit a driver, `insthub list` and the window say
  which servers still run the old code, and `insthub service update` restarts
  them. `insthub.states()` saves what every instrument was set to, next to
  your data. ([running servers](docs/running-servers.md))

## Documentation

| Read this | To learn |
|---|---|
| [How insthub works](docs/architecture.md) | the pieces, what happens during a call and a stream, how programs find each other, what happens when things break, how the window is built, and why it is built this way |
| [Adding an instrument](docs/adding-a-device.md) | putting your instrument on the bus step by step: the config file and every key in it, trying it, keeping it running, changing it later, what to do when it does not work |
| [Using insthub](docs/guide.md) | writing devices, putting existing drivers on the bus, calls, streams, errors, GUIs, the window, extensions, recipes, the command line |
| [Running servers](docs/running-servers.md) | starting servers, keeping them running in the background, who sets up what, a driver package that depends on insthub, several computers |
| [AI agents](docs/agents.md) | letting Claude Code or another agent use the instruments: setup, the tools, what comes back |
| [Design](docs/design.md) | the rules every change follows, extensions, recipes, and what we learned from other lab-control projects |
| [examples/](examples/) | four runnable examples, a file of recipes, and [a reference extension](examples/extension) to start your own from, all on simulated instruments |

## Status

- 760 tests cover calls, streams, device lifecycle, finding servers,
  reconnecting, mixed insthub versions, the command line, config files,
  services, extensions, recipes, the GUIs, the agent interface, and how
  little `import insthub` loads. Run them with `python -m pytest tests`
  (about two minutes).
- Developed and tested on Linux with Python 3.11, 3.12 and 3.14. Written to
  run on Windows and macOS, but never run there.
- Not included: passwords or encryption for network connections, clients for
  languages other than Python, a way to reserve a device for a sequence of
  calls, and a way to cancel a command that an instrument is already carrying
  out.

## License

MIT, see [LICENSE](LICENSE).

<details>
<summary><b>Layout of the code</b></summary>

```
insthub/
  device.py     Device, @command, @prop, @periodic, wrap; the per-device thread
  server.py     Server; connections; sending without ever waiting for a client
  client.py     connect, device; proxies, futures, subscriptions, reconnecting
  codec.py      what can be sent, and how it is packed
  wire.py       the layout of a message on a connection
  registry.py   finding servers and devices     errors.py   the exceptions a call can raise
  config.py     servers from a TOML file        tomlfile.py changing one in place, comments kept
  service.py    insthub service: background services, and bringing them up to date
  extensions.py finding, checking and starting extensions (insthub ext, check, open)
  recipes.py    recipes: Python functions you keep, read without running them, run by name
  qt.py         helpers for Qt GUIs             viewer.py   the generic live viewer
  controls.py   a device's settings and commands, for the window and for panels
  editor.py     the window's code boxes: colours, line numbers, completions
  complete.py   what they offer and underline (no Qt): complete_python.py for Python,
                complete_toml.py for TOML
  mcp.py        insthub mcp: the bus for AI agents
  render.py     results as JSON plus files and plots, for agents
  manager.py    insthub gui: the window (refreshing, navigation, actions)
  systray.py    its tray icon
  pages.py      what each page of it shows      forms.py    its dialogs that set things up
  cookbook.py   its recipes: a tile each, one opened to run, the Recipes page
  file_window.py   a file in a window of its own, to read and change all of it
  inventory.py  what it knows of servers and devices, and how it asks them (no Qt)
  widgets.py    its look: colours, icons, tiles  launcher.py its launcher icon
  sim.py        simulated instruments           bench.py    insthub bench
  sim_ui.py     a panel for the simulated scope
  insthub-extension.toml   insthub's own extension: its simulated instruments and that panel
  cli.py        the insthub command
docs/           the pages above
  images/       the README's pictures; screenshots.py takes ui-demo.png from the window
  researches/   dated notes on other lab-control projects, behind the design
examples/       runnable examples
  extension/    the reference extension: a simulated laser, with a panel and an app
tests/
```

</details>
