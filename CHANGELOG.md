# Changelog

All notable changes to this integration are listed here. Versions follow
[Semantic Versioning](https://semver.org/).

## 0.3.1 - beta

- A Home Control server restored from another server's backup names its own
  address again. The backup brought back the address of the server it was made
  on, which leads nowhere once that server is gone, so services outside that
  call Home Assistant (webhooks) were given an address nobody answers. Every
  start puts it right, also on a server restored before this version. An
  address of the person's own stays as it is.

## 0.3.0 - beta

- Alexa and Google Home: a person who links HyperNoesis Home Control in the
  Alexa app or the Google Home app can list and control the devices of this
  home, through HyperNoesis and the relay. Home Assistant's own Alexa and
  Google handlers answer, with configurations of this integration, as Home
  Assistant Cloud does it. Needs control from /voice.
- They reach only the devices control from /voice reaches, by their exact id,
  and never a lock, an alarm, or a garage door, gate or door. A Google QUERY
  or EXECUTE for any other device is refused before Home Assistant's handler
  runs, and so is a malformed one. The person's Alexa tokens and
  authorization code never reach Home Assistant's handler.
- State changes and changes to the exposed devices are reported through
  HyperNoesis, only for a platform someone who reaches this home has linked.
  HyperNoesis tells the home through the relay and in `/me`. Amazon's
  `SKILL_DISABLED_EXCEPTION` stops the Alexa reports until the next directive.
- A device hidden while a report waits to go out is left out of it. Nothing
  is reported after the entry unloads, also when it unloads during Home
  Assistant's first Google report or after a setup that failed, and no
  Google sync goes out after an unlink.
- `lambda/forwarder/`: the AWS Lambda function that passes Alexa's directives
  on to HyperNoesis, with how to deploy it in the three Alexa regions. It
  sends its secret to an https address only and never follows a redirect.

## 0.2.2 - beta

- A new Home Control server takes its public address as Home Assistant's
  external URL from the provision file, once.
- A place (time zone, country, language, currency) this server cannot use is
  dropped with a warning; the server still links itself.

## 0.2.1 - beta

- A new Home Control server takes its owner's time zone, country, language
  and currency from the provision file on its first start; after that they
  are the owner's to change.

## 0.2.0 - beta

For HyperNoesis Home Control, the servers HyperNoesis runs Home Assistant on.
A Home Assistant of your own behaves as before.

- A Home Control server links itself to its owner's account on its first
  start, from a file HyperNoesis leaves in the container; control from /voice
  is on there, since ordering the server is the consent to it.
- Backups to HyperNoesis: a backup agent that stores Home Assistant's
  encrypted automatic backups with HyperNoesis. Only the account's current
  Home Control server has it, while its backups are on; a Home Assistant of
  your own on the same account never does. The server backs up its settings
  (not the history database) every night and keeps seven.
- A server that replaces another restores the other's latest backup once,
  within an hour of its first start; a restore that fails or comes too late
  is reported as a repair issue and never runs over later settings.
- The sign-in survives a restore: the current one is kept in the backups
  folder, which a restore leaves alone, and replaces an older one restored
  from a backup.
- The Home Control page can list the rooms and name the home of each, switch
  the backups on or off, and start a restore, through the relay. Each request
  names its server, and any other Home Assistant refuses it.

## 0.1.0 - beta

First beta.

- Connect a HyperNoesis account with a sign-in through my.home-assistant.io.
- Speech to text, a conversation agent and text to speech for Greek and
  English, for use in an Assist pipeline.
- Device control through Home Assistant's Assist API, carried out in your house.
- A "HyperNoesis" pipeline is created on the first setup.
- Streaming answers: speech starts after the first sentence.
- Two diagnostic sensors: credits left and credits used today.
- A repair issue when the credits run out.
- Removing the integration ends its sign-in on HyperNoesis.
- Greek and English translations.
- Control from /voice: control your home from a voice call at
  www.hypernoesis.ai/voice through `relay.hypernoesis.eu`. Off by default.
  Only safe kinds of exposed devices can be reached; locks, alarms, garage
  doors, gates and doors never can. Every target is checked before a command
  runs.
- A home name per area in the options, for people with more than one house.
- Repair messages when control from /voice moves to another Home Assistant or
  is disconnected in the account.
- The state of the relay connection in the diagnostics.
