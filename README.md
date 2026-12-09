# Animation Harness

HTML ক্যানভাস অ্যানিমেশন ও MP3 থেকে 30 fps, 2160×3840 MP4 তৈরি করার Windows harness। পুরোনো `Custom-Harness`-এর reusable media utilities ব্যবহার করে; public clone-এর জন্য একই helper `legacy_support/`-এ রাখা আছে।

## দ্রুত চালানো

1. Windows 10/11-এ WinGet থাকতে হবে।
2. `Start Bot.bat` চালান। Python 3.11 বা FFmpeg না থাকলে এটি WinGet দিয়ে ইনস্টল করবে; এরপর প্রোজেক্টের `.venv`, Python packages ও Playwright Chromium তৈরি করবে।
3. `input/`-এ একই নামের `.html` ও `.mp3` রাখুন।
4. ভিডিও `output/`-এ তৈরি হবে। একটিমাত্র HTML ও একটি audio থাকলে নাম আলাদা হলেও জোড়া হিসেবে ধরা হয়।

`sound_effects/`-এ cue-র সঙ্গে মেলা নামের SFX দিলে রানার সর্বোচ্চ ছয়টি বসায়। API key integration এখনো সক্রিয় নয়। WinGet অনুপস্থিত থাকলে আগে Python 3.11 ও FFmpeg ইনস্টল করুন। বিস্তারিত নিয়ম [README_BN.md](README_BN.md)-এ।

মূল HTML ও অডিও ইনপুটে থাকে; API key, input media, intermediate render এবং output `.gitignore`-এ বাদ।
