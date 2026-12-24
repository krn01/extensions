# Windows Notes for Forgejo Commands

Use these PowerShell forms when running this skill's Git commands natively on Windows.

## Environment Variables

PowerShell environment variables use `$env:NAME`. Send the token as a header on
each Git network command through Git's environment, not a `git -c` option (which
shows the token in the process list), and never put it in the remote URL. Remove
the variables afterwards, since they stay set for the rest of the session:

```powershell
$env:GIT_CONFIG_COUNT = "1"
$env:GIT_CONFIG_KEY_0 = "http.extraHeader"
$env:GIT_CONFIG_VALUE_0 = "Authorization: token $($env:FORGEJO_TOKEN)"
git push -u origin create-widget
Remove-Item Env:GIT_CONFIG_COUNT, Env:GIT_CONFIG_KEY_0, Env:GIT_CONFIG_VALUE_0
```

## Chained Git Commands

If the installed shell does not support `&&`, run the commands separately and stop if one fails:

```powershell
git remote -v
git branch
git checkout -b create-widget
git add .
git commit -m "Create widget"
$env:GIT_CONFIG_COUNT = "1"
$env:GIT_CONFIG_KEY_0 = "http.extraHeader"
$env:GIT_CONFIG_VALUE_0 = "Authorization: token $($env:FORGEJO_TOKEN)"
git push -u origin create-widget
Remove-Item Env:GIT_CONFIG_COUNT, Env:GIT_CONFIG_KEY_0, Env:GIT_CONFIG_VALUE_0
```

## Redirects

Replace POSIX redirects such as `2>/dev/null` with PowerShell redirects such as `2>$null`.
