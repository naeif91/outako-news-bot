# بوت نشر أخبار الأنمي اليومية على إكس (X)

يسحب هذا المشروع يومياً أحدث خبر أنمي من المصادر اليابانية (**Comic Natalie** و **Anime! Anime!**)، يستخرج الصورة الرسمية للخبر، يلخّصه في تغريدة عربية مختصرة جداً عبر **Gemini API**، وينشره مع الصورة مباشرة على حسابك عبر **X API v2** (مع حفظ الروابط المنشورة لمنع التكرار).

## 1. استخراج المفاتيح المطلوبة (مرة واحدة فقط)

1. **مفاتيح X API (مجاني - Free Tier):**
   - ادخل إلى [X Developer Portal](https://developer.x.com/) وأنشئ Project + App جديد.
   - من **User authentication settings** فعّل **OAuth 1.0a** بصلاحية **Read and write**.
   - من **Keys and tokens** انسخ القيم الأربع التالية:
     - `X_API_KEY` (Consumer Key)
     - `X_API_SECRET` (Consumer Secret)
     - `X_ACCESS_TOKEN`
     - `X_ACCESS_TOKEN_SECRET`
2. **مفتاح Gemini API (مجاني):**
   - استخرج مفتاح `GEMINI_API_KEY` من [Google AI Studio](https://aistudio.google.com/apikey).

## 2. التشغيل التلقائي المجاني عبر GitHub Actions

1. أنشئ مستودعاً (Repository) خاصاً جديداً على GitHub وارفع فيه جميع ملفات هذا المجلد (بما فيها مجلد `.github/workflows/`).
2. من إعدادات المستودع اذهب إلى:
   **Settings → Secrets and variables → Actions → New repository secret**
   وأضف الأسرار الخمسة:
   - `GEMINI_API_KEY`
   - `X_API_KEY`
   - `X_API_SECRET`
   - `X_ACCESS_TOKEN`
   - `X_ACCESS_TOKEN_SECRET`
3. من تبويب **Actions** اضغط على **Daily Anime News Tweet** ثم **Run workflow** للتجربة الفورية.

## 3. تعديل وقت النشر

الوقت الافتراضي في `.github/workflows/daily_anime_tweet.yml` هو `0 15 * * *` (الساعة **6:00 مساءً بتوقيت الرياض**). عدّل الساعة بتوقيت UTC حسب الوقت اللي يناسبك.

## 4. التجربة المحلية بدون نشر

```bash
pip install -r requirements.txt
export GEMINI_API_KEY="YOUR_KEY"
python anime_tweet_bot.py --dry-run
```
