# Analytics and Privacy

Borg UI has optional product analytics.

It is used to understand broad product usage and error patterns. It should not include backup contents, Borg repository contents, passphrases, SSH keys, private hostnames, private IP addresses, or raw repository paths.

A banner after first login asks whether to allow analytics, with "Allow analytics" and "No thanks" as equal choices and nothing pre-selected. No page view or usage event is sent before the answer. Those made while the banner is open wait in the tab (at most 100) and go out only if the user allows analytics; No thanks or closing the tab throws them away. The answer itself and a later opt-out are each counted as a single event. Error reports and MCP server events do not wait for the answer. Error reports from the web UI stop when that user turns analytics off; backend error reports and MCP server events stop once any user on the install turns it off. Users can change the setting later in Settings > Preferences.

Events go to Borg UI's own analytics service at `t.borgui.com`, not to a third-party analytics product. The [trust page](trust) lists exactly what each event contains. Installs on versions before this change send to Umami Cloud until they are updated.

## Disable

Open Settings > Preferences and turn analytics off.

If analytics is disabled or preferences cannot be loaded, tracking is skipped.
