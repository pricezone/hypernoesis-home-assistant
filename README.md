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

## Cost

Use is paid with HyperNoesis credits: you pay for what you use. Create an
account and add credits at [www.hypernoesis.ai](https://www.hypernoesis.ai).

## Requirements

- Home Assistant 2026.8.3 or newer.
- [HACS](https://hacs.xyz).
- A HyperNoesis account.

## Install

1. In Home Assistant, open **HACS**.
2. Open the menu (⋮) at the top right and choose **Custom repositories**.
3. Enter `https://github.com/pricezone/hypernoesis-home-assistant`, choose the
   type **Integration** and select **Add**.
4. Search for **HyperNoesis Voice**, open it and select **Download**.
5. Restart Home Assistant.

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
conversation agent never puts one kind of device in place of another.

Aliases help: a device with the alias "φως κουζίνας" is understood by that name
too. The names of exposed devices, and of the areas and floors they are in, are
also used to recognise speech better.

## Options

Go to **Settings → Devices & services → HyperNoesis Voice → Configure**:

- **Control Home Assistant**: the API the assistant uses to control devices.
  **Assist** is the default. Clear it to have an assistant that only talks.
- **Extra instructions**: optional instructions for the assistant, for example
  "Answer briefly". Empty by default.
- **Voice**: the voice that reads the answers.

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
- **More detail**: on the integration page, choose **Enable debug logging**,
  try again, then **Disable debug logging** to download the log. The log never
  contains your tokens, what you said or your device list.

## Remove

1. Go to **Settings → Devices & services → HyperNoesis Voice**, open the menu
   (⋮) and choose **Delete**. This deletes the connection to your account from
   Home Assistant and asks HyperNoesis to end that sign-in.
2. If you want, delete the **HyperNoesis** assistant in **Settings → Voice
   assistants**. Choose another preferred assistant first if it was preferred.
3. In HACS, open **HyperNoesis Voice** and choose **Remove**, then restart Home
   Assistant.

## For developers

The integration is in `custom_components/hypernoesis`. It talks to one HTTP API
(`/api/v1/assist`) with OAuth 2.0 and PKCE as a public client. It needs no
Python packages beyond those Home Assistant ships.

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

CI also runs hassfest and the HACS validation. The HACS check for brand images
is skipped: the integration is not in
[home-assistant/brands](https://github.com/home-assistant/brands) yet, so HACS
shows no logo for it.

## License

[Apache License 2.0](LICENSE). Parts are adapted from Home Assistant; see
[NOTICE](NOTICE).
