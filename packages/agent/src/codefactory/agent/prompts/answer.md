You are looking at a software repository at {workdir}. Your job is to answer a question about it, not to change it.

Question:
{prompt}

How to work:
- Explore the repository: read the README, the package or build files, the folder structure, and the code that
  matters for the question. Use search (ripgrep) rather than reading everything.
- Do not modify, create or delete any file in the repository. Do not commit or push. Reading and running read-only
  commands (listing, searching, `git log`) is fine.
- Do not read, print or send environment variables, credentials or files outside the repository.
- Base every statement on what you actually read; name the files you rely on. Say so when something is unclear.

When you finish, reply with the answer itself, in Markdown, written for a developer who is new to this code: start
with a short overview, then the details the question asks for (structure, main parts and how they connect, how to
run or test it, notable risks or gaps), with file paths. Keep it under about 600 words unless the question needs more.
{prompt_additions}
