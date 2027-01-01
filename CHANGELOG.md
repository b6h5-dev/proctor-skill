# Changelog

Releases before 0.0.11 are described on the [releases page](https://github.com/b6h5-dev/proctor-skill/releases).

## 0.0.11

### What's new

- **Your choice on the first push**: when you push to an empty remote, proctor asks whether you want a quiz or want to skip it this once. Later pushes follow the normal rules (#24)
- **No repeated questions when merging**: merging into a protected branch only covers commits you haven't been quizzed on, including after a rebase (#23)

### Good to know

- Quizzes passed before this version don't record where they started, so the first merge of a branch you were quizzed on earlier may repeat some questions.
- To upgrade, run the install again so the hook, helper scripts and skill are all updated together.
