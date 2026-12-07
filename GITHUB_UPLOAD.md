# Upload SPHINX to GitHub

1. Create a **new empty repository** on GitHub. Do not initialize it with a README, license, or `.gitignore` because those files are already included here.
2. Extract this ZIP and open a terminal in the extracted `SPHINX-GitHub-Ready` directory.
3. Run:

```bash
git init
git add .
git status --short   # review the exact files before committing
git commit -m "Prepare SPHINX 0.2.0-rc5 source repository"
git branch -M main
git remote add origin https://github.com/YOUR-USERNAME/YOUR-REPOSITORY.git
git push -u origin main
```

4. Open the repository's **Actions** tab and wait for the Python 3.10–3.12 CI matrix to finish. Do not create a public release/tag until those checks pass.

This is a source-repository upload. It does not publish the package to PyPI, deploy a service, or create a GitHub Release.
