# Analytics and Privacy

Borg UI has optional product analytics.

It is used to understand broad product usage and error patterns. It should not include backup contents, Borg repository contents, passphrases, SSH keys, private hostnames, private IP addresses, or raw repository paths.

After first login a dialog asks whether to allow analytics, with "Allow analytics" and "No thanks" as equal choices and nothing pre-selected. The app works the same either way.

- **Usage data** (page views and which features are used) is sent only after a user chooses Allow. Anything done before that is not recorded.
- **Error reports** are sent from the start, before the question is answered. Reports from the web UI stop when that user chooses No thanks or turns analytics off; backend error reports stop once any user on the install does.
- **MCP server events** also do not wait for the answer, and stop once any user on the install turns analytics off.

The answer itself and a later opt-out are each counted as a single event. Users can change the setting later in Settings > Preferences.

Events go to Borg UI's own analytics service at `t.borgui.com`, not to a third-party analytics product. The [trust page](trust) lists exactly what each event contains. Installs on versions before this change send to Umami Cloud until they are updated.

## Disable

Open Settings > Preferences and turn analytics off.

If analytics is disabled, tracking is skipped. If preferences cannot be loaded, no new usage events are recorded, but usage events already queued and error reports are still sent.
