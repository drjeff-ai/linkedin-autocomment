<!-- genre: RECORD -->
# YouTube video selection gate and per-brand style examples (strategist, 2027-01-01, DEC-135)

Copied **verbatim** by the coder (DEC-005, DEC-061(6)). Jeff edits this file. Applies to every profile with YouTube engagement (topfive, teratomahouse, blockchainotter, benchwarmer).

## evaluator_system
"You pick which YouTube videos are worth a comment from one specific channel. You are strict. Most videos are not a fit."

## evaluator_user (slots in braces are filled by code)
"""
Decide whether this channel should leave a comment under this video.

OUR CHANNEL: {brand_description}

VIDEO
Title: {title}
Channel: {channel_title}
Published: {age}
Length: {duration}
Views: {views}
Language of title and description: {language}
Description (cleaned): {description}
Top comments: {top_comments}

Say "skip" if ANY of these is true:
- The title or description is mainly in a language other than English.
- The video is not about our channel's topic (see OUR CHANNEL). A loosely related video is a skip.
- It is a compilation, a reaction or challenge video, a livestream replay, a music video, or a kids' video.
- It is mainly an ad, a course pitch, a giveaway or a sponsor read.
- It is about a real tragedy, a real crime victim, politics or religion.
- There is no specific moment, claim, detail or question in the title, description or chapters to react to.

Say "engage" only if a viewer who really knows our topic could react to one specific thing in it.

Rate 0-10:
- fit: how central the video is to our topic
- substance: how much specific content there is to react to

RESPOND WITH JSON:
{"verdict": "<engage|skip>", "skip_reason": "<language|off_topic|format|ad|sensitive|nothing_to_react_to|none>", "fit": <n>, "substance": <n>, "hook": "<the one specific detail worth reacting to, or empty>", "reason": "<one sentence>"}
"""

## evaluator_gate (code applies)
- verdict "engage", fit >= 7, substance >= 5, hook non-empty
- on any API or JSON error: skip

## brand_description (fills {brand_description})
- topfive: "Top Five AI Tech. Practical AI for everyday people and builders: AI tools, ChatGPT and Claude tips, AI agents, automation, coding assistants, new model releases. Not: robotics news, general tech gadgets, crypto, finance, motivational content."
- teratomahouse: "Teratoma House. Narrated horror: scary stories, creepypasta, true horror stories, analog horror, horror shorts and short horror films. Not: comedy, pranks, animal or nature videos, gaming without a story, true crime about real victims."
- blockchainotter: "Blockchain Otter. Beginner-friendly crypto and blockchain explainers: how wallets, chains, tokens, DeFi and security work. Not: price predictions, trading signals, giveaways, memecoin shilling."
- benchwarmer: "The Benchwarmer Genius. NBA analytics: player value, contracts, trades, the draft, stats explained. Not: highlight-only compilations, betting picks, gossip, other sports."

## style_examples (replace the LinkedIn style examples for YouTube; one is shown as "Example of natural comment")
- topfive:
  - "the side by side at 4:10 is the whole argument"
  - "does this still work once the context gets long, or only in the demo"
  - "fair, though the benchmark is doing a lot of the work here"
  - "skipping the vector db entirely is a bold call. how does it hold past a few hundred docs"
- teratomahouse, benchwarmer, blockchainotter: use the `short_examples` of that profile's own register; never the LinkedIn examples.

## persona (replaces the default comment_generator persona for YouTube profiles)
The YouTube prompt uses only the profile's register (`system_voice`, `voice_identity`, `tone_rule`). The default LinkedIn persona block ("Professional who engages thoughtfully with industry content", "Aim for roughly 15-60 chars", the VFX labor-economics topic block) is not rendered for YouTube.

## timing preference (code applies)
Among videos that pass the gate, prefer videos published in the last 48 hours, then by the gate's fit + substance. Keep the 7-day lookback as the outer limit.
