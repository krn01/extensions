# Windows Notes for Forgejo Commands

Use these PowerShell forms when running this skill's Git commands natively on Windows.

## Environment Variables

PowerShell environment variables use `$env:NAME`. Send the token as a header on
each Git network command; never put it in the remote URL:

```powershell
git -c http.extraHeader="Authorization: token $($env:FORGEJO_TOKEN)" push -u origin create-widget
```

## Chained Git Commands

If the installed shell does not support `&&`, run the commands separately and stop if one fails:

```powershell
git remote -v
git branch
git checkout -b create-widget
git add .
git commit -m "Create widget"
git -c http.extraHeader="Authorization: token $($env:FORGEJO_TOKEN)" push -u origin create-widget
```

## Redirects

Replace POSIX redirects such as `2>/dev/null` with PowerShell redirects such as `2>$null`.
