# Animation Harness

HTML অ্যানিমেশন থেকে অডিওসহ উল্লম্ব 4K MP4 তৈরির আলাদা প্রকল্প। এটি `Custom-Harness`-এর ফাইল পরিবর্তন করে না।

## পুরোনো হারনেস থেকে পুনর্ব্যবহার

`harness.py` আগে পাশাপাশি থাকা `Custom-Harness/media_utils.py` import করে। সেই পুরোনো ফাইল না থাকলে `legacy_support/media_utils.py`-এর verbatim copy ব্যবহার করে। ফলে file-ready check, rotating log, single-instance lock ও FFmpeg encoder selection পুরোনো হারনেসের কোডই। পুরোনো `config.py` ও `video_pipeline.py` এখানে লাগানো হয়নি: সেগুলো speech/subtitle ও সাধারণ ভিডিও reframing-এর জন্য; HTML canvas recording এবং music/SFX mix-এর জন্য নয়। নতুন Python কোড browser capture, cue/effect match এবং audio mix/export-এ সীমিত।

## ফোল্ডারের নিয়ম

- `input/নাম.html` — অ্যানিমেশন
- `input/নাম.mp3` — ওই অ্যানিমেশনের মিউজিক; HTML-এর basename একই হতে হবে
- `sound_effects/` — সব অ্যানিমেশনের জন্য নামযুক্ত `.wav`, `.mp3`, `.m4a` বা `.ogg` ইফেক্ট
- `output/` — তৈরি MP4
- `completed/`, `failed/`, `processing/`, `logs/` — কাজের অবস্থা ও লগ
- `apikey/` — ব্যক্তিগত API key রাখার জন্য সংরক্ষিত; সব ফাইল Git থেকে উপেক্ষিত। Gemini/Grok API integration এখনো সক্রিয় নয়, তাই key file যোগ করলেও বর্তমান রানার সেগুলো পড়বে না।

## চালানো

Windows 10/11-এ WinGet থাকলে শুধু `Start Bot.bat` চালালেই হবে। Python 3.11 বা FFmpeg না থাকলে batch file WinGet দিয়ে ইনস্টল করে। এরপর আলাদা `.venv`, Python packages এবং Playwright Chromium ইনস্টল করে রানার চালায়। পুরোনো `Custom-Harness`-এর Python পরিবেশ থাকলে সেটি শুধু নতুন `.venv` বানানোর base হিসেবে ব্যবহার হয়; পুরোনো environment-এ package যোগ হয় না।

HTML ও MP3-এর নাম একই হলে basename মিলিয়ে জোড়া হয়। `input`-এ ঠিক একটি HTML ও একটি অডিও থাকলে নাম আলাদা হলেও সেগুলো এক জোড়া ধরা হয়। মূল ইনপুট সরানো হয় না।

## অডিও নির্বাচন

HTML-এর নির্দিষ্ট cue সময় ও SFX ফাইলের বর্ণনামূলক নাম মিলিয়ে সর্বোচ্চ ছয়টি ইফেক্ট বসানোর নিয়ম আছে। বর্তমানে AI API ব্যবহার হয় না।

## 4K

চূড়ান্ত MP4 9:16, 2160×3840, 30 fps। Playwright Chromium-এ capture source HTML-এর 720×1280 ক্যানভাসে হয় এবং FFmpeg-এ 4K-তে upscale হয়; এই পদ্ধতিতে মূল HTML-এর ক্যানভাস যতটা detail দেয়, তার বেশি detail তৈরি হয় না।
