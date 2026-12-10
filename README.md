# Animation Harness

HTML ক্যানভাস অ্যানিমেশন ও MP3 থেকে 30 fps, 2160×3840 MP4 তৈরি করার Windows harness। পুরোনো `Custom-Harness`-এর reusable media utilities ব্যবহার করে; public clone-এর জন্য একই helper `legacy_support/`-এ রাখা আছে।

## দ্রুত চালানো

1. Windows 10/11-এ WinGet থাকতে হবে।
2. `Start Bot.bat` চালান। সিস্টেমে Python 3.11 (যেমন 3.11.9) বা FFmpeg না থাকলে এটি WinGet দিয়ে ইনস্টল করবে; এরপর প্রোজেক্টের `.venv`, Python packages ও Playwright Chromium তৈরি করবে। বট বন্ধ করতে `Ctrl+C` বা `Stop Bot.bat` ব্যবহার করুন।
3. `input/`-এ একই নামের `.html` ও `.mp3` রাখুন।
4. ভিডিও `output/`-এ তৈরি হবে। একটিমাত্র HTML ও একটি audio থাকলে নাম আলাদা হলেও জোড়া হিসেবে ধরা হয়।

`sound_effects/`-এ ইফেক্ট ফাইল রাখলে রানার HTML-এর `cue.*` ট্যাগ, `apikey/`-তে থাকা Gemini/Grok/OpenAI API key (AI টাইমলাইন বিশ্লেষণ), অথবা অফলাইন টাইমলাইন ম্যাচিং দিয়ে সর্বোচ্চ ছয়টি মানানসই SFX ঠিক সেকেন্ডে বসায় এবং কনসোলে তালিকা দেখায়। WinGet অনুপস্থিত থাকলে আগে Python 3.11 (যেমন 3.11.9) ও FFmpeg ইনস্টল করুন। বিস্তারিত নিয়ম [README_BN.md](README_BN.md)-এ।

মূল HTML ও অডিও ইনপুটে থাকে; API key, input media, intermediate render এবং output `.gitignore`-এ বাদ।
