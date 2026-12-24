# Forge AI — Agentic App Builder

Forge AI turns a product brief into a structured application project. It plans the architecture, generates files in small batches, validates file actions, previews supported static projects, and exports the project to GitHub or Netlify.

## What it can do

- **Plan before coding:** creates a file manifest and implementation milestones before generating code.
- **Build larger projects:** generates up to 24 planned files in batches instead of asking the model to emit an entire application in one oversized response.
- **Iterate:** edit an existing project while preserving files outside the requested change.
- **Reference a website:** paste a public URL to inspect its visible structure and use it as design inspiration.
- **Preview and edit:** inspect the generated HTML preview, edit individual files, and download the full project ZIP.
- **GitHub export:** create or update a repository, choose public/private visibility for new repositories, push all changes in one Git commit, and optionally enable GitHub Pages or open a pull request.
- **Netlify export:** publish a deploy-ready static ZIP through the authenticated Netlify API. The site ID is saved per project so later publishes update the same site.
- **Safer project handling:** rejects absolute paths and parent-directory traversal, limits individual generated files, and excludes common secret files from ZIP and GitHub exports.

## Run locally

1. Use Python 3.11 or newer.
2. Create and activate a virtual environment.
3. Install dependencies:

   ```bash
   pip install -r requirements.txt
   ```

4. Set the required environment variable:

   ```bash
   export COMPLEX_AI_KEY="your-server-side-ai-key"
   ```

   On Windows PowerShell:

   ```powershell
   $env:COMPLEX_AI_KEY="your-server-side-ai-key"
   ```

5. Start Forge:

   ```bash
   streamlit run app.py
   ```

Optional: set `NETLIFY_AUTH_TOKEN` in the server environment to prefill the Netlify token field. Otherwise, paste a Netlify personal access token in the Preview tab. The token is kept in the Streamlit session and is not written into project files.

## Deploy on Streamlit Community Cloud

- Connect this repository to Streamlit Community Cloud.
- Add `COMPLEX_AI_KEY` to the app's Secrets settings.
- Optionally add `NETLIFY_AUTH_TOKEN` to Secrets if you want to prefill the Netlify publishing token.
- Do not commit `.streamlit/secrets.toml`, `.env`, or real credentials.

## Exporting projects

### GitHub

Open the **GitHub** tab, enter a GitHub fine-grained personal access token, choose a repository name and branch, choose public/private visibility for a newly created repository, and push. The token needs repository Contents read/write; enable Pages and Pull requests permissions only if those options are selected.

### Netlify

Open **Preview**, enter a Netlify personal access token, and choose **Publish to Netlify**. Static, deploy-ready project files are uploaded directly. Later publishes reuse the saved Netlify site.

For projects using React/Vite or another framework that requires a build command, export to GitHub and connect the repository to Netlify once. Configure the build command and publish directory (for example, `npm run build` and `dist`). Netlify's Git integration then builds and deploys on pushes. A raw ZIP upload is not a substitute for running a framework build.

## AI-generated application architecture

The builder chooses a stack based on the requested product. Small projects can use modular HTML/CSS/JavaScript; larger products may use React, TypeScript, Vite, npm dependencies, and serverless functions. Generated apps should include setup instructions, real interactions, responsive layouts, and accessibility basics.

AI and other privileged integrations must run server-side. Generated browser code must never contain Forge's AI key, GitHub tokens, Netlify tokens, or other secrets. Configure required secrets as environment variables in the hosting provider.

## Current limitations

- The built-in iframe preview is intended for projects with a directly runnable HTML entry point. Framework source projects that need compilation should be built by Netlify through a Git-connected deployment.
- Project metadata is saved to the Streamlit host's temporary filesystem. On hosting environments that reset temporary storage, projects may not survive a full container restart. Download the ZIP or push to GitHub regularly for durable storage.
- Website scraping is best-effort; pages that require sign-in or client-side rendering may not be fully captured.
