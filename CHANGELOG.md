# Changelog

All notable changes to this integration are listed here. Versions follow
[Semantic Versioning](https://semver.org/).

## Unreleased

- Control from /voice: control your home from a voice call at
  www.hypernoesis.ai/voice through `relay.hypernoesis.eu`. Off by default.
  Only safe kinds of exposed devices can be reached; locks, alarms, garage
  doors, gates and doors never can. Every target is checked before a command
  runs.
- A home name per area in the options, for people with more than one house.
- Repair messages when control from /voice moves to another Home Assistant or
  is disconnected in the account.
- The state of the relay connection in the diagnostics.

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
