[readme.md](https://github.com/user-attachments/files/36266331/readme.md)
# OutakoNews Bot — بوت أخبار الأنمي المباشر على إكس (X)

بوت مؤتمت بالكامل لمتابعة أحدث أخبار الأنمي من المصادر اليابانية والعالمية، وترتيبها عبر **نظام كيو ذكي بالأولوية**، وصياغتها كتغريدات عربية مباشرة ومختصرة مرفقة بالصورة الرسمية للخبر (ورابط العرض التشويقي الرسمي من YouTube إن وُجد)، ثم نشرها تلقائياً على منصة **X** عبر **X API v2 (OAuth 2.0)** و**Gemini API**.

## المصادر المعتمدة

يراقب البوت 4 مصادر أخبار أنمي رئيسية بشكل مستمر:

- **Comic Natalie** (`natalie.mu`) — مصدر ياباني مباشر
- **Anime! Anime!** (`animeanime.jp`) — مصدر ياباني مباشر
- **MyAnimeList News** (`myanimelist.net`)
- **Anime News Network** (`animenewsnetwork.com`)

## آلية العمل والكيو الذكي

- **كيو متجدد لآخر 72 ساعة:** في كل تشغيل (كل 30 دقيقة)، يجمع البوت جميع أخبار الأنمي غير المنشورة من آخر 72 ساعة. إذا نزل أكثر من خبر في نفس الفترة، ينشر الأعلى أولوية فقط ويُبقي البقية في الكيو لتُنشر تلقائياً في الفترات الهادئة.
- **ترتيب الأولويات عبر Gemini:** يُرتّب المرشحين في الكيو حسب الأهمية كالتالي:
  1. أخبار الأنميات ذات التقييم العالي والشعبية الكبرى (أعمال الصدارة والسلاسل الرئيسية).
  2. أخبار الاستوديوهات ذات التقييم العالي (مثل MAPPA، ufotable، Madhouse، Kyoto Animation، Wit Studio، CloverWorks، Bones، A-1 Pictures، Science SARU، Production I.G، Sunrise، Trigger، Shaft، Toei Animation).
  3. باقي أخبار الأنمي الحقيقية، مع تفضيل الأحدث عند تساوي الأهمية.
- **منع التكرار بين المصادر:** يحفظ البوت الروابط وعناوين الأخبار المنشورة في `posted_urls.json` حتى لا يتكرر نشر نفس الخبر إذا غطّاه أكثر من موقع.
- **فلترة تلقائية صارمة:** يستبعد البوت تلقائياً المحتوى غير اللائق (NSFW/R18)، والبضائع والمجسمات والفعاليات التجارية، وأخبار الألعاب واللايف أكشن والمسرحيات، مع تنظيف النص من أي أحرف يابانية.
- **الوسائط والروابط:** يرفع الصورة الرسمية عالية الجودة للخبر عبر X API v2 (مع ضغط وتحجيم تلقائي عند الحاجة)، ويرفق رابط العرض الدعائي الرسمي من YouTube إذا كان موجوداً داخل الخبر.

## المتطلبات والمفاتيح (GitHub Secrets)

لتشغيل البوت عبر **GitHub Actions**، أضف الأسرار التالية في المستودع من:
**Settings → Secrets and variables → Actions → New repository secret**

| المتغير | الوصف |
| :--- | :--- |
| `GEMINI_API_KEY` | مفتاح Gemini API من [Google AI Studio](https://www.google.com/search?q=https%3A%2F%2Faistudio.google.com%2Fapikey) |
| `X_CLIENT_ID` | معرّف تطبيق X (OAuth 2.0 Confidential Client) من [X Developer Console](https://www.google.com/search?q=https%3A%2F%2Fdeveloper.x.com%2F) |
| `X_CLIENT_SECRET` | المفتاح السري لتطبيق X (OAuth 2.0) |
| `X_REFRESH_TOKEN` | توكن التحديث الأولي بصلاحيات `tweet.read tweet.write users.read media.write offline.access` |
| `GH_PAT` | توكن GitHub بصلاحية `Secrets: Read and write` لتحديث `X_REFRESH_TOKEN` تلقائياً بعد كل تشغيل |

### متغيرات اختيارية (Environment Variables)

يمكن تعديلها داخل ملف `.github/workflows/daily_anime_tweet.yml`:

| المتغير | القيمة الافتراضية | الوظيفة |
| :--- | :--- | :--- |
| `MAX_TWEETS_PER_DAY` | `15` | الحد الأقصى لعدد التغريدات اليومية |
| `QUEUE_WINDOW_HOURS` | `72` | عدد الساعات التي يبحث فيها البوت داخل الكيو |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | نموذج Gemini المستخدم في الترتيب والصياغة |

## التشغيل والجدولة التلقائية

- يعمل البوت عبر GitHub Actions (`.github/workflows/daily_anime_tweet.yml`)، مع تدوير تلقائي لـ `X_REFRESH_TOKEN` وحفظ تلقائي لسجل `posted_urls.json` بعد كل تغريدة.
- لضمان تشغيل دقيق كل 30 دقيقة بدون تأخيرات GitHub Actions cron، يُنصح بربط خدمة جدولة خارجية مجانية مثل **cron-job.org** لإرسال طلب `POST` إلى نقطة `workflow_dispatch`:
  ```text
  https://api.github.com/repos/<OWNER>/<REPO>/actions/workflows/daily_anime_tweet.yml/dispatches
  ```
  مع Body: `{"ref":"main"}` وتوكن GitHub بصلاحية `Actions: Read and write`.

## التجربة المحلية بدون نشر

يمكنك اختبار جلب الأخبار، والترتيب، وصياغة التغريدة محلياً بدون النشر الفعلي على X:

```bash
pip install -r requirements.txt
export GEMINI_API_KEY="YOUR_KEY"
python anime_tweet_bot.py --dry-run
```

## هيكل المشروع

- `anime_tweet_bot.py` — السكربت الرئيسي لجلب الأخبار، والفلترة، والكيو الذكي، والصياغة، والنشر.
- `.github/workflows/daily_anime_tweet.yml` — ملف أتمتة GitHub Actions وتدوير التوكن.
- `posted_urls.json` — سجل الأخبار المنشورة لمنع التكرار (يُحدَّث تلقائياً).
- `requirements.txt` — مكتبات Python المطلوبة.
