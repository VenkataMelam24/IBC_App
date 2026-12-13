# IBC Kitchen: Alexa skill for IBC_App

The skill sends everything the user says (one catch-all `TalkIntent`) to `POST /alexa/skill` on
IBC_App. The voice brain (`voice/brain.py`) answers with Groq (`VOICE_GROQ_MODEL`, free tier) and
falls back to Claude Haiku (`VOICE_CLAUDE_MODEL`) when Groq is rate limited, failing or slow.

## Set up
1. Deploy IBC_App on a public https address.
2. Alexa developer console → Create skill → Custom, "Provision your own" backend.
3. Build → JSON Editor: paste `skill-package/interactionModels/custom/en-IN.json` (same for en-GB / en-US if used). Save and Build.
4. Endpoint → HTTPS → `https://<IBC_App address>/alexa/skill`, certificate: "My development endpoint is a sub-domain of a domain that has a wildcard certificate" (Railway / Azure style hosts).
5. Copy the Skill ID into the app's environment as `ALEXA_SKILL_ID`. Also set `GROQ_API_KEY` and `ANTHROPIC_API_KEY`.
6. Test tab → Development. Say "open i. b. c. kitchen": Alexa reads a 6-digit code. Enter it in IBC_App → Alexa.

## Recon reminders on the Echo (notifications)
7. In the skill's manifest (`skill.json`, already set): permission `alexa::devices:all:notifications:write` and the event `AMAZON.MessageAlert.Activated`.
8. Developer console → Build → Permissions → turn on "Alexa Skill Messaging" and copy the Client ID and Client Secret into `ALEXA_CLIENT_ID` / `ALEXA_CLIENT_SECRET`.
9. Each user: Alexa app → Skills → IBC Kitchen → Settings → allow notifications.
10. Schedule `python manage.py send_recon_reminders` every 15 minutes (cron `*/15 * * * *`). It sends once per recon day, from 18:30 Berlin on Mondays and Fridays (`RECON_TIME`), only while recon is due. Test any time with `--force`.
