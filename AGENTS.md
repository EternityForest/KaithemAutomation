# AGENTs.md

- Output only what is asked.
- If uncertain: say UNKNOWN or omit. Do not guess.
- Bullets > prose. Prefer deletion over verbosity.
- Do not rewrite whole files; make surgical edits.
- Read use cooperskeep-code-style when planning large changes, it contains guidance on project UX and dev practices.
- Check the warnings from ty
- Avoid "any" in typescript if practical.
- New UI should be client side only or use builtins like SimpleDialog, avoid large server side templates
- New UI should use Lit.js, avoid vanilla JS
- UI compliles with Vite
- Almost all pages should use /api/style/style.css which brings in Barrel for you. Use Barrel.css primitives instead of new CSS when possible.

## Architecture

See DESIGN.md


## Stop Conditions

- Missing repo context → ask / stop
- Destructive ops (rm, force push, prod deploy, publish to pypi) → stop
