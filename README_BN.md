# Animation Harness

HTML অ্যানিমেশন থেকে অডিওসহ উল্লম্ব 4K MP4 তৈরির আলাদা প্রকল্প। এটি `Custom-Harness`-এর ফাইল পরিবর্তন করে না।

## পুরোনো হারনেস থেকে পুনর্ব্যবহার

`harness.py` আগে পাশাপাশি থাকা `Custom-Harness/media_utils.py` import করে। সেই পুরোনো ফাইল না থাকলে `legacy_support/media_utils.py`-এর verbatim copy ব্যবহার করে। ফলে file-ready check, rotating log, single-instance lock ও FFmpeg encoder selection পুরোনো হারনেসের কোডই। পুরোনো `config.py` ও `video_pipeline.py` এখানে লাগানো হয়নি: সেগুলো speech/subtitle ও সাধারণ ভিডিও reframing-এর জন্য; HTML canvas recording এবং music/SFX mix-এর জন্য নয়। নতুন Python কোড browser capture, cue/effect match এবং audio mix/export-এ সীমিত।

## ফোল্ডারের নিয়ম

- `input/নাম.html` — অ্যানিমেশন
- `input/নাম.mp3` — ওই অ্যানিমেশনের মিউজিক; HTML-এর basename একই হতে হবে
- `sound_effects/` — সব অ্যানিমেশনের জন্য `.wav`, `.mp3`, `.m4a` বা `.ogg` ইফেক্ট এবং স্থায়ী AI অডিও ডাটাবেস `sfx_catalog.json`
- `output/` — ভিডিওর গল্প/বিষয় অনুযায়ী অর্থবহ নামে তৈরি 4K MP4 (যেমন `Warmth Takes Effort From Both.mp4`)
- `completed/`, `failed/`, `processing/`, `logs/` — কাজের অবস্থা ও লগ
- `apikey/` — ব্যক্তিগত API key (`.txt` ফাইলে Gemini `AIza...`, xAI Grok `xai-...`, Groq `gsk_...`, OpenRouter বা OpenAI key) রাখার জন্য সংরক্ষিত; সব ফাইল Git থেকে উপেক্ষিত। এখানে key থাকলে রানার স্বয়ংক্রিয়ভাবে HTML অ্যানিমেশনের টাইমলাইন বিশ্লেষণ করে `sound_effects/` থেকে মানানসই ইফেক্ট বেছে নেয়।

## চালানো

Windows 10/11-এ WinGet থাকলে শুধু `Start Bot.bat` চালালেই হবে। সিস্টেমে Python 3.11 (যেমন Python 3.11.9) বা FFmpeg ইনস্টল করা থাকলে সেটিই ব্যবহার করবে, না থাকলে batch file WinGet দিয়ে ইনস্টল করে নেবে। এরপর আলাদা `.venv`, Python packages এবং Playwright Chromium ইনস্টল করে রানার চালায়। পুরোনো `Custom-Harness`-এর Python পরিবেশ থাকলে সেটি শুধু নতুন `.venv` বানানোর base হিসেবে ব্যবহার হয়; পুরোনো environment-এ package যোগ হয় না। চলমান বট বন্ধ করতে `Ctrl+C` অথবা `Stop Bot.bat` চালান।

HTML ও MP3-এর নাম একই হলে basename মিলিয়ে জোড়া হয়। `input`-এ ঠিক একটি HTML ও একটি অডিও থাকলে নাম আলাদা হলেও সেগুলো এক জোড়া ধরা হয়। মূল ইনপুট সরানো হয় না।

## অডিও নির্বাচন

১) HTML-এ স্পষ্ট `cue.*` টাইমস্ট্যাম্প থাকলে সেটি আগে ব্যবহার হয়; ২) না থাকলে `apikey/`-এর AI API দিয়ে সম্পূর্ণ HTML কোডের গল্প ও টাইমলাইন পড়ে ভিডিওর জন্য একটি অর্থবহ ইংরেজি নাম (`video_title`) এবং `sound_effects/` থেকে সর্বোচ্চ ছয়টি মানানসই ইফেক্ট, সঠিক সেকেন্ড ও ভলিউম ব্যালেন্স নির্বাচন করা হয়; ৩) প্রতিটি SFX ফাইলের শুরুতে থাকা ফাঁকা নীরবতা (leading silence) অটো-ট্রিম, ভলিউম ক্যালিব্রেশন (`-6 dBFS` রেফারেন্স), মিউজিক Sidechain Auto-Ducking এবং `-14 LUFS` Studio Loudness Mastering প্রয়োগ করা হয়। রেন্ডারের সময় কনসোল ও লগে প্রতিটি নির্বাচিত SFX-এর নাম, সময় ও ভলিউম দেখানো হয়।

## 4K

চূড়ান্ত MP4 9:16, 2160×3840, 30 fps। Playwright Chromium-এ HTML-এর ক্যানভাস (যেমন 540×960 বা 720×1280) স্বয়ংক্রিয়ভাবে নেটিভ 2160×3840 (True 4K) রেজোলিউশনে স্কেল করে Frame-by-Frame পদ্ধতিতে রেন্ডার ও সরাসরি FFmpeg-এ পাঠানো হয়; ফলে কোনো ফ্রেম ড্রপ বা আপস্কেল ব্লার ছাড়াই শার্প 4K আউটপুট তৈরি হয়।
