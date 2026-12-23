# HyperNoesis Voice for Home Assistant

**Beta.** This integration works, but it is new. Expect changes, and please
report problems in the [issue tracker](https://github.com/pricezone/hypernoesis-home-assistant/issues).

HyperNoesis Voice adds a voice assistant in Greek and English to Home
Assistant. It gives your Assist pipeline three parts from
[HyperNoesis](https://www.hypernoesis.ai):

- **Speech to text**: turns what you say into text.
- **Conversation agent**: answers you and can control the devices you allow.
- **Text to speech**: reads the answer aloud. Speech starts after the first
  sentence, so you do not wait for the whole answer.

Devices are controlled by Home Assistant itself, in your house, through its
built-in Assist API. HyperNoesis suggests what to do; Home Assistant does it.
HyperNoesis never gets access to your Home Assistant.

You can also control your home from a voice call at
[www.hypernoesis.ai/voice](https://www.hypernoesis.ai/voice), also when you
are away. This is off by default; see [Control from /voice](#control-from-voice).

## What leaves your house

When you talk to an assistant that uses HyperNoesis, these are sent to
HyperNoesis to make the answer:

- the audio of your command,
- the text of your command and of the conversation so far,
- the names and states of the devices you expose to Assist, and the names of
  the areas and floors they are in,
- any extra instructions you write in the options,
- the text of each answer, to read it aloud.

HyperNoesis does not store them. The AI and voice providers that HyperNoesis
uses process them under their own terms. HyperNoesis keeps only the amounts of
use (for example, how many requests and how much audio), for billing. See the
[privacy policy](https://www.hypernoesis.ai/legal/privacy).

Nothing is sent while nobody is talking to the assistant, except a small check
when Home Assistant starts and once a day. It keeps the connection to your
account alive and updates your credit balance.

If you turn on [Control from /voice](#control-from-voice), Home Assistant also
keeps a connection open to `relay.hypernoesis.eu`. What passes through it is
described in that section.

## Cost

Use is paid with HyperNoesis credits: you pay for what you use. Create an
account and add credits at [www.hypernoesis.ai](https://www.hypernoesis.ai).

## Requirements

- Home Assistant 2026.8.3 or newer.
- The Marketplace, which Home Assistant 2026.11 and newer carry built in. On
  older versions, [HACS](https://hacs.xyz).
- A HyperNoesis account.

## Install

1. In Home Assistant, open the **Marketplace** from the sidebar. Before 2026.11,
   open **HACS**.
2. Open the menu (⋮) at the top right and choose **Custom repositories**.
3. Add `https://github.com/pricezone/hypernoesis-home-assistant` with the type
   **Integration**. The Marketplace asks you once to connect your GitHub
   account.
4. Search for **HyperNoesis Voice**, open it and select **Install** (in HACS:
   **Download**).
5. Restart Home Assistant.

Home Assistant 2026.11 and newer replace HACS with the Marketplace and delete a
separately installed HACS. The Marketplace takes over what HACS installed.

## Connect your account

1. Go to **Settings → Devices & services** and select **Add integration**.
2. Search for **HyperNoesis Voice**.
3. Sign in to HyperNoesis in the window that opens and allow the access.
4. The sign-in returns to Home Assistant through
   [my.home-assistant.io](https://my.home-assistant.io). The first time, it asks
   for the address of your Home Assistant.

You can connect each HyperNoesis account once.

## Choose the pipeline

On the first setup the integration creates an assistant called
**HyperNoesis**, in the language of your Home Assistant. It does not replace
the assistant you use now. To use it:

- **As your main assistant**: go to **Settings → Voice assistants**, open the
  menu (⋮) of **HyperNoesis** and choose **Set as preferred**.
- **On one voice device**: open the device in **Settings → Devices & services**
  and set its **Assistant** to **HyperNoesis**.

The HyperNoesis assistant first tries Home Assistant's own commands ("Prefer
handling commands locally"). Simple commands like "turn on the kitchen light"
are then carried out by Home Assistant directly, without asking the
HyperNoesis conversation agent. Speech to text and text to speech still use
HyperNoesis.

Such commands are also the fastest: you hear the answer about two seconds
after you stop speaking. Home Assistant recognises a device by its name or an
alias, so give your devices the names you say ("φώτα της κουζίνας", "bedroom
light"). A question, or a command in other words, goes to the conversation
agent and takes a few seconds longer.

If you delete or rename this assistant, it is not created again. To make a new
one, add an assistant in **Settings → Voice assistants** and choose HyperNoesis
for speech to text, conversation agent and text to speech.

## Which devices to expose

The assistant can see and control only the devices you expose to Assist. Go to
**Settings → Voice assistants → Expose** and choose them there. Expose only
what you want to control by voice: each exposed device is sent with every
command, as described above.

Doors, garage doors, gates and locks need care. Home Assistant's own commands
act on every exposed device, so "open the garage door" opens an exposed garage
door. Expose them only if you want to open them by voice. The HyperNoesis
conversation agent never puts one kind of device in place of another. From a
call at /voice they can never be reached, exposed or not.

Aliases help: a device with the alias "φως κουζίνας" is understood by that name
too. The names of exposed devices, and of the areas and floors they are in, are
also used to recognise speech better.

## Control from /voice

With this option you can control your home from a voice call at
[www.hypernoesis.ai/voice](https://www.hypernoesis.ai/voice), from anywhere.
It is **off by default**. While it is off, Home Assistant does not connect to
the relay and nothing in this section applies.

### Turn it on

1. Go to **Settings → Devices & services → HyperNoesis Voice → Configure**.
2. Turn on **Control from /voice** and select **Submit**.
3. If your Home Assistant has areas, the next step asks for the **home** of
   each room. Leave the default ("Home", or "Σπίτι" in Greek) if all rooms are
   in one house. If you have more than one house, give each its own name, for
   example "Summer house". The assistant at /voice then says "Summer house –
   Kitchen", so two kitchens are not mixed up. With one name for all rooms,
   rooms keep their plain names.
4. Select **Submit**.

To turn it off, clear **Control from /voice** in the same place. Home
Assistant closes the connection at once.

### What can be reached

Only devices that you [expose to Assist](#which-devices-to-expose) **and**
that are of a safe kind:

- lights, switches, fans, climate, humidifiers, water heaters, media players,
  vacuums, lawn mowers and to-do lists;
- blinds, shades, shutters, curtains, awnings and dampers;
- sensors, binary sensors and the weather, to read only.

**Locks, alarms, garage doors, gates and doors are never reachable from
outside the house**, even when they are exposed to Assist. Neither are
windows, covers that do not say what kind they are, valves, sirens, buttons,
scenes, scripts, automations, helpers, groups, cameras, or any other kind of
device. Home Assistant checks every target of a command before it runs: by
name, alias, room, floor, or a command for a whole kind of device. If a
command would reach even one device that is not allowed, nothing runs.

A switch can be wired to anything. If a switch opens a door or a gate (for
example the relay of a gate opener), do not expose it to Assist. Or turn it
into a lock or a cover with Home Assistant's **Change device type of a
switch** helper, and check that the switch itself is no longer exposed.

Control from /voice has its own rules. It does not use the **Control Home
Assistant** option.

### Alexa and Google Home

While control from /voice is on, the Alexa app and the Google Home app can
reach this home too: link **HyperNoesis Home Control** there with your
HyperNoesis account. People you let control your home through HyperNoesis can
link it with theirs.

Alexa and Google Home reach exactly the devices listed in
[What can be reached](#what-can-be-reached), and never a lock, an alarm, or a
garage door, gate or door. Home Assistant answers them with its own Alexa and
Google handlers, as Home Assistant Cloud does, so the devices look the same as
with Home Assistant Cloud. A request that names any other device, or a
device by its id in other letter case, is refused for that device before
anything runs.

State changes of those devices, and changes to which devices are exposed, go
to HyperNoesis, which passes them on to Amazon and Google. Home Assistant sends
them only for a platform that someone who reaches this home has linked;
HyperNoesis tells it which.

### What passes through relay.hypernoesis.eu

Home Assistant connects out to `relay.hypernoesis.eu`; no port is opened in
your router. It signs in with the connection to your HyperNoesis account. The
relay passes these between /voice and your Home Assistant, and stores none of
them:

- when it connects, and when your exposed devices, areas or language change:
  the names, aliases, kind and room of the devices that can be reached, the
  names of their rooms and homes, the commands Home Assistant offers and its
  language; on connecting also the versions of Home Assistant and of this
  integration;
- during a call: each command the assistant at /voice asks for (for example
  "turn on the Kitchen light") and its result, including the states of the
  devices that can be reached when it asks for them;
- for Alexa and Google Home: each of their requests (for example the list of
  devices, or "turn on the Kitchen light") and Home Assistant's answer, which
  includes the names, rooms and states of the devices that can be reached.
  Your Amazon or Google sign-in is not among them: HyperNoesis removes it
  first, and Home Assistant drops any left.

State changes for Alexa and Google Home do not pass through the relay. Home
Assistant sends them to `www.hypernoesis.ai` with the connection to your
account, only while one of them is linked.

Nothing else from your Home Assistant passes through the relay. What you say
in the call is handled by /voice as described in the
[privacy policy](https://www.hypernoesis.ai/legal/privacy).

### One Home Assistant per account

Only one Home Assistant per HyperNoesis account can use control from /voice
at a time. If another Home Assistant with the same account turns it on, this
one stops and shows a repair message. To take it back, open the options here
and select **Submit**.

## Options

Go to **Settings → Devices & services → HyperNoesis Voice → Configure**:

- **Control Home Assistant**: the API the assistant uses to control devices.
  **Assist** is the default. Clear it to have an assistant that only talks.
- **Extra instructions**: optional instructions for the assistant, for example
  "Answer briefly". Empty by default.
- **Voice**: the voice that reads the answers.
- **Control from /voice**: control your home from a voice call at
  www.hypernoesis.ai/voice. Off by default; see
  [Control from /voice](#control-from-voice).

## Sensors

The integration adds two diagnostic sensors: **Credits left** and **Credits
used today**. They update once a day.

## Troubleshooting

- **"Your HyperNoesis credits have run out"**: add credits at
  [www.hypernoesis.ai](https://www.hypernoesis.ai). The repair message goes
  away by itself after the next request that works.
- **The assistant says the daily limit is reached**: your account has a daily
  limit. Try again tomorrow.
- **Home Assistant asks you to sign in again**: the connection to your account
  was lost, for example because Home Assistant was off for more than 30 days.
  **Settings → Devices & services** shows HyperNoesis Voice with a request to
  sign in again. Select it and sign in with the same account; another account
  is refused.
- **The assistant does not control a device**: check that the device is
  exposed (see above) and that **Control Home Assistant** is set in the options.
- **The assistant cannot reach HyperNoesis**: check the internet connection of
  Home Assistant. If it keeps happening, open an issue.
- **"Control from /voice moved to another Home Assistant"**: another Home
  Assistant with the same account turned on control from /voice. To use this
  one again, open the options and select **Submit**.
- **"Control from /voice was disconnected"**: this home was disconnected in
  your HyperNoesis account. To connect it again, open the options and select
  **Submit** with **Control from /voice** turned on.
- **/voice cannot reach a device**: check that it is exposed to Assist and of
  a kind that can be reached (see [What can be reached](#what-can-be-reached)).
  The diagnostics of the integration show whether the connection to the relay
  is up.
- **More detail**: on the integration page, choose **Enable debug logging**,
  try again, then **Disable debug logging** to download the log. The log never
  contains your tokens, what you said or your device list.

## Remove

1. Go to **Settings → Devices & services → HyperNoesis Voice**, open the menu
   (⋮) and choose **Delete**. This deletes the connection to your account from
   Home Assistant and asks HyperNoesis to end that sign-in.
2. If you want, delete the **HyperNoesis** assistant in **Settings → Voice
   assistants**. Choose another preferred assistant first if it was preferred.
3. In the Marketplace, open **HyperNoesis Voice** and choose **Uninstall** (in
   HACS: **Remove**), then restart Home Assistant.

## For developers

The integration is in `custom_components/hypernoesis`. It talks to one HTTP API
(`/api/v1/assist`) with OAuth 2.0 and PKCE as a public client. It needs no
Python packages beyond those Home Assistant ships.

Control from /voice is a WebSocket from Home Assistant to
`wss://relay.hypernoesis.eu/v1/home` (`relay.py`). The tools and the prompt it
sends come from a separate LLM API, `hypernoesis_remote` (`remote.py`), that
checks every target before an intent runs. The API is registered only while
the option is on, and is not offered in the options of the conversation agent.

### Another server

To connect to another HyperNoesis server, for example a test server, set the
environment variable `HYPERNOESIS_BASE_URL` for Home Assistant before you add
the integration:

```sh
HYPERNOESIS_BASE_URL=https://test.example.com
```

The address must use `https`, except for `localhost` and `127.0.0.1`. The base
URL is stored in the config entry when it differs from the default, so reauth
uses the same server. The entry's title then shows the host, and Home Assistant
logs a warning once at startup. The OAuth `resource` stays
`https://www.hypernoesis.ai/api/v1/assist`.

To use another relay, set `HYPERNOESIS_RELAY_URL`, for example
`wss://relay.example.com/v1/home`. It must use `wss`, except `ws` for
`localhost` and `127.0.0.1`. Otherwise control from /voice stays off and Home
Assistant logs an error.

### Tests

The Home Assistant versions the tests use are in `versions.env`: the oldest
supported one (`HOME_ASSISTANT_MIN`) and the newest (`HOME_ASSISTANT_VERSION`),
each with its
[pytest-homeassistant-custom-component](https://github.com/MatthewFlamm/pytest-homeassistant-custom-component)
version. CI reads the same file, so a version bump is a change of that file
alone, plus `hacs.json` when the minimum changes.

With [uv](https://docs.astral.sh/uv/) and Python 3.14:

```sh
uv venv --python 3.14 .venv-min
VIRTUAL_ENV="$PWD/.venv-min" script/install-test-env min
.venv-min/bin/python -m pytest

uv venv --python 3.14 .venv-latest
VIRTUAL_ENV="$PWD/.venv-latest" script/install-test-env latest
.venv-latest/bin/python -m pytest
.venv-latest/bin/ruff check .
.venv-latest/bin/ruff format --check .
```

`script/install-test-env` installs Home Assistant, then the test plugin with
Home Assistant's own pins taking precedence, then the requirements of the
integrations the tests set up. The root `conftest.py` loads the test plugin
itself; it explains why.

The Alexa forwarder in `lambda/forwarder/` has its own tests, with Node.js 22:
`node --test lambda/forwarder/index.test.mjs`. Its README says how to deploy
it.

CI also runs hassfest and the HACS validation. The HACS check for brand images
is skipped: the integration is not in
[home-assistant/brands](https://github.com/home-assistant/brands) yet, so HACS
shows no logo for it.

## License

[Apache License 2.0](LICENSE). Parts are adapted from Home Assistant; see
[NOTICE](NOTICE).
