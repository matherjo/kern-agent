-- KERN Local Agent - macOS double-click installer (cv/log 2026-07-21, JM directive).
--
-- Thin GUI wrapper around macos.sh -- no logic duplicated. Collects the
-- tenant token via a dialog, then runs the exact same tested macos.sh
-- bootstrap (download+verify+quarantine-strip+launchd+self-test+telemetry)
-- that the terminal path already uses.
--
-- Unsigned/unnotarized (Phase 0, no Apple Developer ID yet): opening this
-- .app for the first time triggers Gatekeeper's "cannot be opened" warning.
-- The user goes to System Settings > Privacy & Security > "Open Anyway",
-- then confirms "Open Anyway" again -- a one-time GUI click-through, not
-- Terminal. Documented on the install page, not hidden.
--
-- Compiled by CI via `osacompile` (ships with macOS, no extra toolchain).

try
	set theToken to text returned of (display dialog "Paste the personal token from your KERN onboarding email:" default answer "" with title "KERN Agent Installer" buttons {"Cancel", "Install"} default button "Install")
on error number -128
	-- user clicked Cancel
	return
end try

if (theToken as string) is "" then
	display alert "KERN Agent Installer" message "A token is required to continue. Check your onboarding email, or contact KERN support if you cannot find it." as critical
	return
end if

display notification "Connecting to KERN and installing the agent..." with title "KERN Agent Installer"

try
	set installCmd to "curl -fsSL https://app.kernai.org/local-agent/macos.sh | bash -s -- " & quoted form of theToken
	do shell script installCmd
	display alert "KERN Agent Installed" message "The KERN Local Agent is installed and running in the background. You can close this window." as informational
on error errMsg
	display alert "Install Failed" message "Something went wrong:" & return & errMsg & return & return & "Contact KERN support -- this message will help us diagnose it quickly." as critical
end try
