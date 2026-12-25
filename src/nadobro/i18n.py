import contextlib
import contextvars
import logging
from typing import Callable, Optional
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, KeyboardButton

_log = logging.getLogger(__name__)

SUPPORTED_LANGS = {"en", "zh", "fr", "ar", "ru", "ko"}

_ACTIVE_LANG: contextvars.ContextVar[str] = contextvars.ContextVar("nadobro_active_lang", default="en")


def normalize_lang(lang: str | None) -> str:
    value = (lang or "en").strip().lower()
    if value in SUPPORTED_LANGS:
        return value
    # Accept BCP-47 / device locales like "en-US", "zh-Hans", "ko_KR" by
    # falling back to the primary subtag.
    base = value.replace("_", "-").split("-", 1)[0]
    return base if base in SUPPORTED_LANGS else "en"


@contextlib.contextmanager
def language_context(lang: str | None):
    token = _ACTIVE_LANG.set(normalize_lang(lang))
    try:
        yield
    finally:
        _ACTIVE_LANG.reset(token)


def get_active_language() -> str:
    return normalize_lang(_ACTIVE_LANG.get())


# ---------------------------------------------------------------------------
# Coverage telemetry + optional runtime auto-translation.
#
# Historically a catalog miss silently returned the English source string,
# making partial coverage invisible. We now (1) record every miss so coverage
# gaps are measurable, and (2) allow an optional translator to be registered
# (e.g. an LLM-backed, cached translator) to fill misses at runtime. The
# default behaviour is unchanged: with no translator registered, a miss still
# returns the English base string.
# ---------------------------------------------------------------------------
_MISSING_TRANSLATIONS: set[tuple[str, str]] = set()
_MISSING_CAP = 5000
_AUTO_TRANSLATOR: Optional[Callable[[str, str], Optional[str]]] = None
_AUTO_CACHE: dict[tuple[str, str], str] = {}


def register_auto_translator(fn: Optional[Callable[[str, str], Optional[str]]]) -> None:
    """Register a fallback translator ``fn(source_text, lang) -> translated|None``.

    Pass ``None`` to disable. Results are cached per (lang, source). The default
    (no translator) keeps the original behaviour of falling back to English.
    """
    global _AUTO_TRANSLATOR
    _AUTO_TRANSLATOR = fn


def get_missing_translations() -> list[tuple[str, str]]:
    """Return (lang, source_string) pairs seen with no catalog entry."""
    return sorted(_MISSING_TRANSLATIONS)


def clear_missing_translations() -> None:
    _MISSING_TRANSLATIONS.clear()


def _record_missing(lang: str, text: str) -> None:
    if len(_MISSING_TRANSLATIONS) < _MISSING_CAP:
        _MISSING_TRANSLATIONS.add((lang, text))


def _resolve_missing(base: str, lang: str) -> str:
    """Resolve a catalog miss: cached → auto-translator → English base."""
    cached = _AUTO_CACHE.get((lang, base))
    if cached is not None:
        return cached
    _record_missing(lang, base)
    if _AUTO_TRANSLATOR is not None:
        try:
            translated = _AUTO_TRANSLATOR(base, lang)
            if translated:
                _AUTO_CACHE[(lang, base)] = translated
                return translated
        except Exception:  # never let translation break delivery
            _log.warning("auto-translator failed lang=%s", lang, exc_info=False)
    return base


def get_user_language(telegram_id: int) -> str:
    # Lazy import avoids circular imports.
    from src.nadobro.users.user_service import get_user
    user = get_user(telegram_id)
    return normalize_lang(getattr(user, "language", "en"))


LANGUAGE_LABELS = {
    "en": "English",
    "zh": "中文",
    "fr": "Français",
    "ar": "العربية",
    "ru": "Русский",
    "ko": "한국어",
}


_LABELS = {
    "💬 Ask Nadobro": {
        "zh": "💬 询问 Nadobro",
        "fr": "💬 Demander à Nadobro",
        "ar": "💬 اسأل نادوبرو",
        "ru": "💬 Спросить Nadobro",
        "ko": "💬 나도브로에게 질문",
    },
    "💰 Nado Vault": {
        "zh": "💰 Nado 金库",
        "fr": "💰 Coffre Nado",
        "ar": "💰 خزنة نادو",
        "ru": "💰 Хранилище Nado",
        "ko": "💰 나도 볼트",
    },
    "🔔 Alerts": {
        "zh": "🔔 提醒",
        "fr": "🔔 Alertes",
        "ar": "🔔 التنبيهات",
        "ru": "🔔 Оповещения",
        "ko": "🔔 알림",
    },
    "🎁 Referrals": {
        "zh": "🎁 推荐",
        "fr": "🎁 Parrainage",
        "ar": "🎁 الإحالات",
        "ru": "🎁 Рефералы",
        "ko": "🎁 추천",
    },
    "⚙️ Settings": {
        "zh": "⚙️ 设置",
        "fr": "⚙️ Paramètres",
        "ar": "⚙️ الإعدادات",
        "ru": "⚙️ Настройки",
        "ko": "⚙️ 설정",
    },
    "🔗 Official Links": {
        "zh": "🔗 官方链接",
        "fr": "🔗 Liens officiels",
        "ar": "🔗 الروابط الرسمية",
        "ru": "🔗 Официальные ссылки",
        "ko": "🔗 공식 링크",
    },
    "◀ Back": {
        "zh": "◀ 返回",
        "fr": "◀ Retour",
        "ar": "◀ رجوع",
        "ru": "◀ Назад",
        "ko": "◀ 뒤로",
    },
    "🏆 Market Radar": {
        "zh": "🏆 市场雷达",
        "fr": "🏆 Radar du marché",
        "ar": "🏆 رادار السوق",
        "ru": "🏆 Рыночный радар",
        "ko": "🏆 마켓 레이더",
    },
    "📁 Portfolio": {
        "zh": "📁 投资组合",
        "fr": "📁 Portefeuille",
        "ar": "📁 المحفظة",
        "ru": "📁 Портфель",
        "ko": "📁 포트폴리오",
    },
    "💼 Link Wallet": {
        "zh": "💼 关联钱包",
        "fr": "💼 Lier le portefeuille",
        "ar": "💼 ربط المحفظة",
        "ru": "💼 Привязать кошелёк",
        "ko": "💼 지갑 연결",
    },
    "Next ▶": {
        "zh": "下一页 ▶",
        "fr": "Suivant ▶",
        "ar": "التالي ▶",
        "ru": "Далее ▶",
        "ko": "다음 ▶",
    },
    "◀ Prev": {
        "zh": "◀ 上一页",
        "fr": "◀ Précédent",
        "ar": "◀ السابق",
        "ru": "◀ Назад",
        "ko": "◀ 이전",
    },
    "⚙️ Advanced": {
        "zh": "⚙️ 高级",
        "fr": "⚙️ Avancé",
        "ar": "⚙️ متقدم",
        "ru": "⚙️ Расширенно",
        "ko": "⚙️ 고급",
    },
    "🎯 Choose Asset": {
        "zh": "🎯 选择资产",
        "fr": "🎯 Choisir l'actif",
        "ar": "🎯 اختر الأصل",
        "ru": "🎯 Выбрать актив",
        "ko": "🎯 자산 선택",
    },
    "📊 Performance": {
        "zh": "📊 表现",
        "fr": "📊 Performance",
        "ar": "📊 الأداء",
        "ru": "📊 Показатели",
        "ko": "📊 성과",
    },
    "📊 Exits": {
        "zh": "📊 离场",
        "fr": "📊 Sorties",
        "ar": "📊 الخروج",
        "ru": "📊 Выходы",
        "ko": "📊 청산",
    },
    "📋 Active Alerts": {
        "zh": "📋 活跃提醒",
        "fr": "📋 Alertes actives",
        "ar": "📋 التنبيهات النشطة",
        "ru": "📋 Активные оповещения",
        "ko": "📋 활성 알림",
    },
    "🔔 Create Alert": {
        "zh": "🔔 创建提醒",
        "fr": "🔔 Créer une alerte",
        "ar": "🔔 إنشاء تنبيه",
        "ru": "🔔 Создать оповещение",
        "ko": "🔔 알림 생성",
    },
    "🛡 Risk": {
        "zh": "🛡 风险",
        "fr": "🛡 Risque",
        "ar": "🛡 المخاطر",
        "ru": "🛡 Риск",
        "ko": "🛡 리스크",
    },
    "📈 Price Above": {
        "zh": "📈 价格高于",
        "fr": "📈 Prix au-dessus",
        "ar": "📈 السعر أعلى من",
        "ru": "📈 Цена выше",
        "ko": "📈 가격 이상",
    },
    "📉 Price Below": {
        "zh": "📉 价格低于",
        "fr": "📉 Prix en dessous",
        "ar": "📉 السعر أقل من",
        "ru": "📉 Цена ниже",
        "ko": "📉 가격 이하",
    },
    "🟢 PnL Above": {
        "zh": "🟢 盈亏高于",
        "fr": "🟢 PnL au-dessus",
        "ar": "🟢 الربح/الخسارة أعلى",
        "ru": "🟢 PnL выше",
        "ko": "🟢 손익 이상",
    },
    "🔴 PnL Below": {
        "zh": "🔴 盈亏低于",
        "fr": "🔴 PnL en dessous",
        "ar": "🔴 الربح/الخسارة أقل",
        "ru": "🔴 PnL ниже",
        "ko": "🔴 손익 이하",
    },
    "🏠 Home": {
        "zh": "🏠 首页",
        "fr": "🏠 Accueil",
        "ar": "🏠 الرئيسية",
        "ru": "🏠 Главная",
        "ko": "🏠 홈",
    },
    "🤖 Trade Console": {
        "zh": "🤖 交易控制台",
        "fr": "🤖 Console Trading",
        "ar": "🤖 وحدة التداول",
        "ru": "🤖 Торговая консоль",
        "ko": "🤖 트레이드 콘솔",
    },
    "📁 Portfolio Deck": {
        "zh": "📁 投资组合",
        "fr": "📁 Portefeuille",
        "ar": "📁 المحفظة",
        "ru": "📁 Портфель",
        "ko": "📁 포트폴리오",
    },
    "💼 Wallet Vault": {
        "zh": "💼 钱包",
        "fr": "💼 Coffre Wallet",
        "ar": "💼 المحفظة",
        "ru": "💼 Кошелек",
        "ko": "💼 월렛",
    },
    "🧠 Strategy Lab": {
        "zh": "🧠 策略实验室",
        "fr": "🧠 Lab Stratégie",
        "ar": "🧠 مختبر الاستراتيجيات",
        "ru": "🧠 Лаборатория стратегий",
        "ko": "🧠 전략 랩",
    },
    "🔔 Alert Engine": {
        "zh": "🔔 提醒中心",
        "fr": "🔔 Alertes",
        "ar": "🔔 التنبيهات",
        "ru": "🔔 Центр оповещений",
        "ko": "🔔 알림 엔진",
    },
    "⚙️ Control Panel": {
        "zh": "⚙️ 控制面板",
        "fr": "⚙️ Panneau de contrôle",
        "ar": "⚙️ لوحة التحكم",
        "ru": "⚙️ Панель управления",
        "ko": "⚙️ 제어 패널",
    },
    "🌐 Execution Mode": {
        "zh": "🌐 执行模式",
        "fr": "🌐 Mode d'exécution",
        "ar": "🌐 وضع التنفيذ",
        "ru": "🌐 Режим исполнения",
        "ko": "🌐 실행 모드",
    },
    "🏆 Nado Points": {
        "zh": "🏆 Nado 积分",
        "fr": "🏆 Points Nado",
        "ar": "🏆 نقاط نادو",
        "ru": "🏆 Баллы Nado",
        "ko": "🏆 나도 포인트",
    },
    "🎁 Refer Friends": {
        "zh": "🎁 邀请朋友",
        "fr": "🎁 Parrainer",
        "ar": "🎁 ادعُ الأصدقاء",
        "ru": "🎁 Пригласить",
        "ko": "🎁 친구 초대",
    },
    "👛 Wallet": {
        "zh": "👛 钱包",
        "fr": "👛 Wallet",
        "ar": "👛 المحفظة",
        "ru": "👛 Кошелек",
        "ko": "👛 월렛",
    },
    "⚡ Strategies": {
        "zh": "⚡ 策略",
        "fr": "⚡ Stratégies",
        "ar": "⚡ الاستراتيجيات",
        "ru": "⚡ Стратегии",
        "ko": "⚡ 전략",
    },
    "❓ Help / Support": {
        "zh": "❓ 帮助 / 支持",
        "fr": "❓ Aide / Support",
        "ar": "❓ المساعدة / الدعم",
        "ru": "❓ Помощь / Поддержка",
        "ko": "❓ 도움말 / 지원",
    },
    "📌 Open Positions": {
        "zh": "📌 查看持仓",
        "fr": "📌 Positions ouvertes",
        "ar": "📌 المراكز المفتوحة",
        "ru": "📌 Открытые позиции",
        "ko": "📌 오픈 포지션",
    },
    "🌐 Language": {
        "zh": "🌐 语言",
        "fr": "🌐 Langue",
        "ar": "🌐 اللغة",
        "ru": "🌐 Язык",
        "ko": "🌐 언어",
    },
    "🛡 Conservative": {
        "zh": "🛡 保守",
        "fr": "🛡 Conservateur",
        "ar": "🛡 محافظ",
        "ru": "🛡 Консервативный",
        "ko": "🛡 보수형",
    },
    "⚖️ Balanced": {
        "zh": "⚖️ 均衡",
        "fr": "⚖️ Équilibré",
        "ar": "⚖️ متوازن",
        "ru": "⚖️ Сбалансированный",
        "ko": "⚖️ 균형형",
    },
    "🔥 Aggressive": {
        "zh": "🔥 激进",
        "fr": "🔥 Agressif",
        "ar": "🔥 هجومي",
        "ru": "🔥 Агрессивный",
        "ko": "🔥 공격형",
    },
    "⚖️ Delta Neutral": {
        "zh": "⚖️ 德尔塔中性",
        "fr": "⚖️ Delta Neutral",
        "ar": "⚖️ دلتا نيوترال",
        "ru": "⚖️ Delta Neutral",
        "ko": "⚖️ 델타 뉴트럴",
    },
    "🔁 Vol Bot": {
        "zh": "🔁 成交量引擎",
        "fr": "🔁 Moteur Volume",
        "ar": "🔁 محرك الحجم",
        "ru": "🔁 Vol Bot",
        "ko": "🔁 볼륨 엔진",
    },
    "🔄 Refresh": {
        "zh": "🔄 刷新",
        "fr": "🔄 Actualiser",
        "ar": "🔄 تحديث",
        "ru": "🔄 Обновить",
        "ko": "🔄 새로고침",
    },
    "📊 Refresh status": {
        "zh": "📊 刷新状态",
        "fr": "📊 Actualiser le statut",
        "ar": "📊 تحديث الحالة",
        "ru": "📊 Обновить статус",
        "ko": "📊 상태 새로고침",
    },
    "🏆 Refresh points": {
        "zh": "🏆 刷新积分",
        "fr": "🏆 Actualiser les points",
        "ar": "🏆 تحديث النقاط",
        "ru": "🏆 Обновить баллы",
        "ko": "🏆 포인트 새로고침",
    },
    "❌ Cancel LOWIQPTS": {
        "zh": "❌ 取消 LOWIQPTS",
        "fr": "❌ Annuler LOWIQPTS",
        "ar": "❌ إلغاء LOWIQPTS",
        "ru": "❌ Отменить LOWIQPTS",
        "ko": "❌ LOWIQPTS 취소",
    },
    "📊 Strategy snapshot": {
        "zh": "📊 策略快照",
        "fr": "📊 Aperçu stratégie",
        "ar": "📊 لمحة استراتيجية",
        "ru": "📊 Снимок стратегии",
        "ko": "📊 전략 스냅샷",
    },
    "🔗 Refresh referrals": {
        "zh": "🔗 刷新推荐",
        "fr": "🔗 Actualiser les parrainages",
        "ar": "🔗 تحديث الإحالات",
        "ru": "🔗 Обновить рефералов",
        "ko": "🔗 추천 새로고침",
    },
    "📊 Refresh copy dashboard": {
        "zh": "📊 刷新跟单面板",
        "fr": "📊 Actualiser le copy trading",
        "ar": "📊 تحديث لوحة النسخ",
        "ru": "📊 Обновить копирование",
        "ko": "📊 카피 트레이딩 새로고침",
    },
    "◀ Back": {
        "zh": "◀ 返回",
        "fr": "◀ Retour",
        "ar": "◀ رجوع",
        "ru": "◀ Назад",
        "ko": "◀ 뒤로",
    },
    "◀ Home": {
        "zh": "◀ 首页",
        "fr": "◀ Accueil",
        "ar": "◀ الرئيسية",
        "ru": "◀ Домой",
        "ko": "◀ 홈",
    },
    "✅ Confirm Trade": {
        "zh": "✅ 确认交易",
        "fr": "✅ Confirmer l'ordre",
        "ar": "✅ تأكيد الصفقة",
        "ru": "✅ Подтвердить сделку",
        "ko": "✅ 거래 확인",
    },
    "❌ Cancel": {
        "zh": "❌ 取消",
        "fr": "❌ Annuler",
        "ar": "❌ إلغاء",
        "ru": "❌ Отмена",
        "ko": "❌ 취소",
    },
    "🟢 Long": {
        "zh": "🟢 做多",
        "fr": "🟢 Long",
        "ar": "🟢 شراء",
        "ru": "🟢 Лонг",
        "ko": "🟢 롱",
    },
    "🔴 Short": {
        "zh": "🔴 做空",
        "fr": "🔴 Short",
        "ar": "🔴 بيع",
        "ru": "🔴 Шорт",
        "ko": "🔴 숏",
    },
    "📈 Market": {
        "zh": "📈 市价",
        "fr": "📈 Marché",
        "ar": "📈 سوق",
        "ru": "📈 Рынок",
        "ko": "📈 시장가",
    },
    "📉 Limit": {
        "zh": "📉 限价",
        "fr": "📉 Limite",
        "ar": "📉 حدّي",
        "ru": "📉 Лимит",
        "ko": "📉 지정가",
    },
    "✏️ Custom": {
        "zh": "✏️ 自定义",
        "fr": "✏️ Personnalisé",
        "ar": "✏️ مخصص",
        "ru": "✏️ Свой",
        "ko": "✏️ 사용자 지정",
    },
    "📐 Set TP/SL": {
        "zh": "📐 设置止盈/止损",
        "fr": "📐 Définir TP/SL",
        "ar": "📐 ضبط TP/SL",
        "ru": "📐 Настроить TP/SL",
        "ko": "📐 TP/SL 설정",
    },
    "⏭ Skip": {
        "zh": "⏭ 跳过",
        "fr": "⏭ Ignorer",
        "ar": "⏭ تخطي",
        "ru": "⏭ Пропустить",
        "ko": "⏭ 건너뛰기",
    },
    "Set TP": {
        "zh": "设置止盈",
        "fr": "Définir TP",
        "ar": "ضبط TP",
        "ru": "Установить TP",
        "ko": "TP 설정",
    },
    "✅ Done": {
        "zh": "✅ 完成",
        "fr": "✅ Terminé",
        "ar": "✅ تم",
        "ru": "✅ Готово",
        "ko": "✅ 완료",
    },
    "🇬🇧 English": {
        "zh": "🇬🇧 英语",
        "fr": "🇬🇧 Anglais",
        "ar": "🇬🇧 الإنجليزية",
        "ru": "🇬🇧 Английский",
        "ko": "🇬🇧 영어",
    },
    "🇨🇳 Chinese": {
        "zh": "🇨🇳 中文",
        "fr": "🇨🇳 Chinois",
        "ar": "🇨🇳 الصينية",
        "ru": "🇨🇳 Китайский",
        "ko": "🇨🇳 중국어",
    },
    "Exit": {
        "zh": "退出",
        "fr": "Quitter",
        "ar": "خروج",
        "ru": "Выйти",
        "ko": "종료",
    },
    "💰 Balance": {
        "zh": "💰 余额",
        "fr": "💰 Solde",
        "ar": "💰 الرصيد",
        "ru": "💰 Баланс",
        "ko": "💰 잔액",
    },
    "⚙️ Configure": {
        "zh": "⚙️ 配置",
        "fr": "⚙️ Configurer",
        "ar": "⚙️ إعداد",
        "ru": "⚙️ Настроить",
        "ko": "⚙️ 설정",
    },
    "📊 Funding": {
        "zh": "📊 资金费率",
        "fr": "📊 Financement",
        "ar": "📊 التمويل",
        "ru": "📊 Фандинг",
        "ko": "📊 펀딩",
    },
    "📊 Status": {
        "zh": "📊 状态",
        "fr": "📊 Statut",
        "ar": "📊 الحالة",
        "ru": "📊 Статус",
        "ko": "📊 상태",
    },
    "💰 Budget": {
        "zh": "💰 预算",
        "fr": "💰 Budget",
        "ar": "💰 الميزانية",
        "ru": "💰 Бюджет",
        "ko": "💰 예산",
    },
    "🎯 Confidence": {
        "zh": "🎯 信心值",
        "fr": "🎯 Confiance",
        "ar": "🎯 الثقة",
        "ru": "🎯 Уверенность",
        "ko": "🎯 신뢰도",
    },
    "📐 Max Leverage": {
        "zh": "📐 最大杠杆",
        "fr": "📐 Levier max",
        "ar": "📐 أقصى رافعة",
        "ru": "📐 Макс. плечо",
        "ko": "📐 최대 레버리지",
    },
    "🔢 Max Positions": {
        "zh": "🔢 最大持仓数",
        "fr": "🔢 Positions max",
        "ar": "🔢 أقصى عدد مراكز",
        "ru": "🔢 Макс. позиций",
        "ko": "🔢 최대 포지션",
    },
    "📋 Game Plan": {
        "zh": "📋 作战计划",
        "fr": "📋 Plan de jeu",
        "ar": "📋 خطة اللعب",
        "ru": "📋 План игры",
        "ko": "📋 게임 플랜",
    },
    "⚖️ Delta Neutral": {
        "zh": "⚖️ Delta 中性",
        "fr": "⚖️ Delta Neutral",
        "ar": "⚖️ Delta محايد",
        "ru": "⚖️ Delta-нейтральный",
        "ko": "⚖️ 델타 뉴트럴",
    },
    "Conservative": {
        "zh": "保守",
        "fr": "Conservateur",
        "ar": "محافظ",
        "ru": "Консервативный",
        "ko": "보수형",
    },
    "Balanced": {
        "zh": "均衡",
        "fr": "Équilibré",
        "ar": "متوازن",
        "ru": "Сбалансированный",
        "ko": "균형형",
    },
    "Aggressive": {
        "zh": "激进",
        "fr": "Agressif",
        "ar": "هجومي",
        "ru": "Агрессивный",
        "ko": "공격형",
    },
    "🔁 Copy Trading": {
        "zh": "🔁 跟单交易",
        "fr": "🔁 Copy Trading",
        "ar": "🔁 نسخ التداول",
        "ru": "🔁 Копи-трейдинг",
        "ko": "🔁 카피 트레이딩",
    },
    "📋 My Copies": {
        "zh": "📋 我的跟单",
        "fr": "📋 Mes copies",
        "ar": "📋 نسخي",
        "ru": "📋 Мои копии",
        "ko": "📋 내 카피",
    },
    "➕ Add Custom Wallet": {
        "zh": "➕ 添加自定义钱包",
        "fr": "➕ Ajouter un wallet",
        "ar": "➕ إضافة محفظة مخصصة",
        "ru": "➕ Добавить кошелек",
        "ko": "➕ 커스텀 월렛 추가",
    },
    "▶ Start Copying": {
        "zh": "▶ 开始跟单",
        "fr": "▶ Commencer à copier",
        "ar": "▶ بدء النسخ",
        "ru": "▶ Начать копирование",
        "ko": "▶ 카피 시작",
    },
    "🛑 Stop": {
        "zh": "🛑 停止",
        "fr": "🛑 Arrêter",
        "ar": "🛑 إيقاف",
        "ru": "🛑 Стоп",
        "ko": "🛑 중지",
    },
    "✅ Confirm & Start": {
        "zh": "✅ 确认并开始",
        "fr": "✅ Confirmer et démarrer",
        "ar": "✅ تأكيد وبدء",
        "ru": "✅ Подтвердить и начать",
        "ko": "✅ 확인 및 시작",
    },
    "⚙️ Manage Traders": {
        "zh": "⚙️ 管理交易员",
        "fr": "⚙️ Gérer les traders",
        "ar": "⚙️ إدارة المتداولين",
        "ru": "⚙️ Управление трейдерами",
        "ko": "⚙️ 트레이더 관리",
    },
    "➕ Add Trader": {
        "zh": "➕ 添加交易员",
        "fr": "➕ Ajouter un trader",
        "ar": "➕ إضافة متداول",
        "ru": "➕ Добавить трейдера",
        "ko": "➕ 트레이더 추가",
    },
    "⏸ Pause": {
        "zh": "⏸ 暂停",
        "fr": "⏸ Pause",
        "ar": "⏸ إيقاف مؤقت",
        "ru": "⏸ Пауза",
        "ko": "⏸ 일시중지",
    },
    "▶ Resume": {
        "zh": "▶ 恢复",
        "fr": "▶ Reprendre",
        "ar": "▶ استئناف",
        "ru": "▶ Возобновить",
        "ko": "▶ 재개",
    },
    "ℹ️ No active copies": {
        "zh": "ℹ️ 没有活跃跟单",
        "fr": "ℹ️ Aucune copie active",
        "ar": "ℹ️ لا توجد نسخ نشطة",
        "ru": "ℹ️ Нет активных копий",
        "ko": "ℹ️ 활성 카피 없음",
    },
    "❌ Remove": {
        "zh": "❌ 移除",
        "fr": "❌ Supprimer",
        "ar": "❌ إزالة",
        "ru": "❌ Удалить",
        "ko": "❌ 제거",
    },
    "✅ Confirm": {
        "zh": "✅ 确认",
        "fr": "✅ Confirmer",
        "ar": "✅ تأكيد",
        "ru": "✅ Подтвердить",
        "ko": "✅ 확인",
    },
    "Until stopped": {
        "zh": "直到手动停止",
        "fr": "Jusqu'à l'arrêt",
        "ar": "حتى الإيقاف",
        "ru": "До остановки",
        "ko": "중지할 때까지",
    },
    "POV Off": {
        "zh": "关闭 POV",
        "fr": "POV désactivé",
        "ar": "إيقاف POV",
        "ru": "POV выкл.",
        "ko": "POV 끄기",
    },
    "🛡 SL / TP": {
        "zh": "🛡 止损 / 止盈",
        "fr": "🛡 SL / TP",
        "ar": "🛡 SL / TP",
        "ru": "🛡 СЛ / ТП",
        "ko": "🛡 손절 / 익절",
    },
    "✏️ Type SL %": {
        "zh": "✏️ 输入止损 %",
        "fr": "✏️ Saisir SL %",
        "ar": "✏️ اكتب SL %",
        "ru": "✏️ Ввести СЛ %",
        "ko": "✏️ 손절 % 입력",
    },
    "✏️ Type TP %": {
        "zh": "✏️ 输入止盈 %",
        "fr": "✏️ Saisir TP %",
        "ar": "✏️ اكتب TP %",
        "ru": "✏️ Ввести ТП %",
        "ko": "✏️ 익절 % 입력",
    },
    "SL off": {
        "zh": "关闭止损",
        "fr": "SL désactivé",
        "ar": "إيقاف SL",
        "ru": "СЛ выкл.",
        "ko": "손절 끄기",
    },
    "TP off": {
        "zh": "关闭止盈",
        "fr": "TP désactivé",
        "ar": "إيقاف TP",
        "ru": "ТП выкл.",
        "ko": "익절 끄기",
    },
}


_TEXTS = {
    "🔁 *Copy Trading*\n": {
        "zh": "🔁 *跟单交易*\n",
        "fr": "🔁 *Copy Trading*\n",
        "ar": "🔁 *نسخ التداول*\n",
        "ru": "🔁 *Копи\\-трейдинг*\n",
        "ko": "🔁 *카피 트레이딩*\n",
    },
    "💰 *Set Copy Budget*\n\nHow much USD to allocate for copy trading this trader?": {
        "zh": "💰 *设置跟单预算*\n\n分配多少美元用于跟单该交易员？",
        "fr": "💰 *Définir le budget*\n\nCombien d'USD allouer au copy trading de ce trader ?",
        "ar": "💰 *تعيين ميزانية النسخ*\n\nكم دولاراً تريد تخصيصه لنسخ هذا المتداول؟",
        "ru": "💰 *Бюджет копирования*\n\nСколько USD выделить для копирования этого трейдера?",
        "ko": "💰 *카피 예산 설정*\n\n이 트레이더를 카피할 USD 예산을 설정하세요\\.",
    },
    "📋 *My Copy Trades*\n": {
        "zh": "📋 *我的跟单交易*\n",
        "fr": "📋 *Mes copies*\n",
        "ar": "📋 *صفقات النسخ الخاصة بي*\n",
        "ru": "📋 *Мои копи\\-сделки*\n",
        "ko": "📋 *내 카피 트레이드*\n",
    },
    "You have no active copy mirrors\\.": {
        "zh": "您没有活跃的跟单镜像\\。",
        "fr": "Aucune copie active\\.",
        "ar": "لا توجد نسخ نشطة\\.",
        "ru": "Нет активных копий\\.",
        "ko": "활성 카피 미러가 없습니다\\.",
    },
    "⚙️ *Manage Copy Traders*\n\nAdd or remove traders from the copy trading pool\\.": {
        "zh": "⚙️ *管理跟单交易员*\n\n在跟单池中添加或删除交易员\\。",
        "fr": "⚙️ *Gérer les traders*\n\nAjoutez ou retirez des traders du pool de copy trading\\.",
        "ar": "⚙️ *إدارة المتداولين*\n\nأضف أو أزل متداولين من مجموعة نسخ التداول\\.",
        "ru": "⚙️ *Управление трейдерами*\n\nДобавляйте или удаляйте трейдеров из пула копирования\\.",
        "ko": "⚙️ *트레이더 관리*\n\n카피 트레이딩 풀에서 트레이더를 추가하거나 제거하세요\\.",
    },
    "PnL": {
        "zh": "盈亏",
        "fr": "PnL",
        "ar": "الربح/الخسارة",
        "ru": "PnL",
        "ko": "PnL",
    },
    "Vol": {
        "zh": "交易量",
        "fr": "Vol",
        "ar": "الحجم",
        "ru": "Объём",
        "ko": "거래량",
    },
    "WR": {
        "zh": "胜率",
        "fr": "TR",
        "ar": "معدل",
        "ru": "ВР",
        "ko": "승률",
    },
    "Trades": {
        "zh": "交易",
        "fr": "Trades",
        "ar": "صفقات",
        "ru": "Сделки",
        "ko": "거래",
    },
    "Budget": {
        "zh": "预算",
        "fr": "Budget",
        "ar": "ميزانية",
        "ru": "Бюджет",
        "ko": "예산",
    },
    "Risk": {
        "zh": "风险",
        "fr": "Risque",
        "ar": "مخاطرة",
        "ru": "Риск",
        "ko": "리스크",
    },
    "Lev": {
        "zh": "杠杆",
        "fr": "Levier",
        "ar": "رافعة",
        "ru": "Плечо",
        "ko": "레버리지",
    },
    "Filled": {
        "zh": "成交",
        "fr": "Exécuté",
        "ar": "منفذة",
        "ru": "Исп",
        "ko": "체결",
    },
    "Failed": {
        "zh": "失败",
        "fr": "Échoué",
        "ar": "فشل",
        "ru": "Ошиб",
        "ko": "실패",
    },
    "ACTIVE": {
        "zh": "活跃",
        "fr": "ACTIF",
        "ar": "نشط",
        "ru": "АКТИВ",
        "ko": "활성",
    },
    "PAUSED": {
        "zh": "已暂停",
        "fr": "EN PAUSE",
        "ar": "متوقف",
        "ru": "ПАУЗА",
        "ko": "일시중지",
    },
    "🔁 *Trader Preview*{curated}\n\nLabel: *{label}*\nWallet: `{wallet}`\nEquity: *{equity}*\nOpen Positions: *{positions}*\nPnL: *{pnl}*\nVolume: *{volume}*\nWin Rate: *{winrate}* \\({filled} filled / {total} total\\)\n\nTap Start Copying to set your budget and risk parameters\\.": {
        "zh": "🔁 *交易员预览*{curated}\n\n标签: *{label}*\n钱包: `{wallet}`\n权益: *{equity}*\n未平仓: *{positions}*\n盈亏: *{pnl}*\n交易量: *{volume}*\n胜率: *{winrate}* \\({filled} 成交 / {total} 总计\\)\n\n点击开始跟单以设置预算和风险参数\\。",
        "fr": "🔁 *Aperçu du trader*{curated}\n\nLabel: *{label}*\nWallet: `{wallet}`\nÉquité: *{equity}*\nPositions ouvertes: *{positions}*\nPnL: *{pnl}*\nVolume: *{volume}*\nTaux de réussite: *{winrate}* \\({filled} exécutés / {total} total\\)\n\nAppuyez sur Commencer à copier pour définir vos paramètres\\.",
        "ar": "🔁 *معاينة المتداول*{curated}\n\nالتسمية: *{label}*\nالمحفظة: `{wallet}`\nالحقوق: *{equity}*\nالمراكز المفتوحة: *{positions}*\nالربح/الخسارة: *{pnl}*\nالحجم: *{volume}*\nمعدل النجاح: *{winrate}* \\({filled} منفذة / {total} إجمالي\\)\n\nاضغط على بدء النسخ لتعيين معاييرك\\.",
        "ru": "🔁 *Обзор трейдера*{curated}\n\nМетка: *{label}*\nКошелёк: `{wallet}`\nЭквити: *{equity}*\nОткрытые позиции: *{positions}*\nPnL: *{pnl}*\nОбъём: *{volume}*\nВинрейт: *{winrate}* \\({filled} исп\\. / {total} всего\\)\n\nНажмите Начать копирование для настройки параметров\\.",
        "ko": "🔁 *트레이더 미리보기*{curated}\n\n라벨: *{label}*\n월렛: `{wallet}`\n에쿼티: *{equity}*\n오픈 포지션: *{positions}*\nPnL: *{pnl}*\n거래량: *{volume}*\n승률: *{winrate}* \\({filled} 체결 / {total} 전체\\)\n\n카피 시작을 눌러 예산 및 리스크 파라미터를 설정하세요\\.",
    },
    "📋 Copy Trade Filled\nTrader: {trader} ({wallet})\n{side} {size} {product}\nHL: ${hl_price} → Nado: ${nado_price}": {
        "zh": "📋 跟单交易已成交\n交易员: {trader} ({wallet})\n{side} {size} {product}\nHL: ${hl_price} → Nado: ${nado_price}",
        "fr": "📋 Copie exécutée\nTrader: {trader} ({wallet})\n{side} {size} {product}\nHL: ${hl_price} → Nado: ${nado_price}",
        "ar": "📋 تم تنفيذ صفقة النسخ\nالمتداول: {trader} ({wallet})\n{side} {size} {product}\nHL: ${hl_price} → Nado: ${nado_price}",
        "ru": "📋 Копи-сделка исполнена\nТрейдер: {trader} ({wallet})\n{side} {size} {product}\nHL: ${hl_price} → Nado: ${nado_price}",
        "ko": "📋 카피 트레이드 체결\n트레이더: {trader} ({wallet})\n{side} {size} {product}\nHL: ${hl_price} → Nado: ${nado_price}",
    },
    "📋 Copy Close Filled\nTrader: {trader} ({wallet})\nClosed {product} position": {
        "zh": "📋 跟单平仓已成交\n交易员: {trader} ({wallet})\n已平仓 {product}",
        "fr": "📋 Clôture copie exécutée\nTrader: {trader} ({wallet})\nPosition {product} fermée",
        "ar": "📋 تم تنفيذ إغلاق النسخ\nالمتداول: {trader} ({wallet})\nتم إغلاق مركز {product}",
        "ru": "📋 Копи-закрытие исполнено\nТрейдер: {trader} ({wallet})\nПозиция {product} закрыта",
        "ko": "📋 카피 종료 체결\n트레이더: {trader} ({wallet})\n{product} 포지션 종료",
    },
    "⚠️ Copy Trade Failed\nTrader: {trader} ({wallet})\n{coin} {side}: {error}": {
        "zh": "⚠️ 跟单交易失败\n交易员: {trader} ({wallet})\n{coin} {side}: {error}",
        "fr": "⚠️ Copie échouée\nTrader: {trader} ({wallet})\n{coin} {side}: {error}",
        "ar": "⚠️ فشل صفقة النسخ\nالمتداول: {trader} ({wallet})\n{coin} {side}: {error}",
        "ru": "⚠️ Копи-сделка не удалась\nТрейдер: {trader} ({wallet})\n{coin} {side}: {error}",
        "ko": "⚠️ 카피 트레이드 실패\n트레이더: {trader} ({wallet})\n{coin} {side}: {error}",
    },
    "ℹ️ Copy Trade Skipped\nTrader opened {coin} — not available on Nado DEX.\nSupported: BTC, ETH, SOL, XRP, BNB, LINK, DOGE": {
        "zh": "ℹ️ 跟单交易已跳过\n交易员开仓 {coin} — 在 Nado DEX 不可用。\n支持: BTC, ETH, SOL, XRP, BNB, LINK, DOGE",
        "fr": "ℹ️ Copie ignorée\nLe trader a ouvert {coin} — non disponible sur Nado DEX.\nSupportés: BTC, ETH, SOL, XRP, BNB, LINK, DOGE",
        "ar": "ℹ️ تم تخطي صفقة النسخ\nفتح المتداول {coin} — غير متوفر على Nado DEX.\nالمدعومة: BTC, ETH, SOL, XRP, BNB, LINK, DOGE",
        "ru": "ℹ️ Копи-сделка пропущена\nТрейдер открыл {coin} — недоступно на Nado DEX.\nПоддерживаются: BTC, ETH, SOL, XRP, BNB, LINK, DOGE",
        "ko": "ℹ️ 카피 트레이드 건너뜀\n트레이더가 {coin} 개시 — Nado DEX에서 지원되지 않음.\n지원: BTC, ETH, SOL, XRP, BNB, LINK, DOGE",
    },
    "No traders available yet\\. Add a custom wallet or ask an admin to add traders\\.": {
        "zh": "尚无可用交易员\\。添加自定义钱包或请求管理员添加交易员\\。",
        "fr": "Pas de traders disponibles\\. Ajoutez un wallet ou demandez à un admin d'ajouter des traders\\.",
        "ar": "لا يوجد متداولون حتى الآن\\. أضف محفظة مخصصة أو اطلب من المسؤول إضافة متداولين\\.",
        "ru": "Трейдеры ещё не добавлены\\. Добавьте кошелёк или попросите админа\\.",
        "ko": "아직 사용 가능한 트레이더가 없습니다\\. 커스텀 월렛을 추가하거나 관리자에게 요청하세요\\.",
    },
    "Select a trader to view details and start copying\\.": {
        "zh": "选择一个交易员查看详情并开始跟单\\。",
        "fr": "Sélectionnez un trader pour voir les détails et commencer à copier\\.",
        "ar": "اختر متداولاً لعرض التفاصيل وبدء النسخ\\.",
        "ru": "Выберите трейдера для просмотра и начала копирования\\.",
        "ko": "트레이더를 선택하여 세부 정보를 확인하고 카피를 시작하세요\\.",
    },
    "⚖️ *Set Risk Factor*\n\nBudget: *${budget}*\n\nRisk factor scales your position size relative to the trader\\. 1x \\= match proportionally\\.": {
        "zh": "⚖️ *设置风险系数*\n\n预算: *${budget}*\n\n风险系数按比例缩放您的跟单仓位\\。1x \\= 按比例匹配\\。",
        "fr": "⚖️ *Facteur de risque*\n\nBudget: *${budget}*\n\nLe facteur de risque ajuste vos tailles par rapport au trader\\. 1x \\= proportionnel\\.",
        "ar": "⚖️ *عامل المخاطرة*\n\nالميزانية: *${budget}*\n\nيضبط عامل المخاطرة حجم صفقاتك مقارنة بالمتداول\\. 1x \\= نسبي\\.",
        "ru": "⚖️ *Коэффициент риска*\n\nБюджет: *${budget}*\n\nКоэффициент масштабирует размеры позиций\\. 1x \\= пропорционально\\.",
        "ko": "⚖️ *리스크 계수 설정*\n\n예산: *${budget}*\n\n리스크 계수는 트레이더 대비 포지션 규모를 조절합니다\\. 1x \\= 비례\\.",
    },
    "📐 *Set Max Leverage*\n\nBudget: *${budget}* \\| Risk: *{risk}x*\n\nSet the maximum leverage cap for copied trades\\.": {
        "zh": "📐 *设置最大杠杆*\n\n预算: *${budget}* \\| 风险: *{risk}x*\n\n设置跟单交易的最大杠杆上限\\。",
        "fr": "📐 *Effet de levier max*\n\nBudget: *${budget}* \\| Risque: *{risk}x*\n\nDéfinissez le levier maximum pour les copies\\.",
        "ar": "📐 *الرافعة المالية القصوى*\n\nالميزانية: *${budget}* \\| المخاطرة: *{risk}x*\n\nحدد الرافعة المالية القصوى للصفقات المنسوخة\\.",
        "ru": "📐 *Макс\\. плечо*\n\nБюджет: *${budget}* \\| Риск: *{risk}x*\n\nУстановите лимит плеча для копи\\-сделок\\.",
        "ko": "📐 *최대 레버리지 설정*\n\n예산: *${budget}* \\| 리스크: *{risk}x*\n\n카피 트레이드의 최대 레버리지를 설정하세요\\.",
    },
    "✅ *Confirm Copy Setup*\n\nTrader: *{trader}*\nBudget: *${budget}*\nRisk Factor: *{risk}x*\nMax Leverage: *{leverage}x*\n\nReady to start?": {
        "zh": "✅ *确认跟单设置*\n\n交易员: *{trader}*\n预算: *${budget}*\n风险系数: *{risk}x*\n最大杠杆: *{leverage}x*\n\n准备开始？",
        "fr": "✅ *Confirmer la configuration*\n\nTrader: *{trader}*\nBudget: *${budget}*\nFacteur de risque: *{risk}x*\nLevier max: *{leverage}x*\n\nPrêt à commencer ?",
        "ar": "✅ *تأكيد إعداد النسخ*\n\nالمتداول: *{trader}*\nالميزانية: *${budget}*\nعامل المخاطرة: *{risk}x*\nالرافعة القصوى: *{leverage}x*\n\nهل أنت جاهز؟",
        "ru": "✅ *Подтвердите копирование*\n\nТрейдер: *{trader}*\nБюджет: *${budget}*\nКоэффициент риска: *{risk}x*\nМакс\\. плечо: *{leverage}x*\n\nНачать?",
        "ko": "✅ *카피 설정 확인*\n\n트레이더: *{trader}*\n예산: *${budget}*\n리스크 계수: *{risk}x*\n최대 레버리지: *{leverage}x*\n\n시작할까요?",
    },
    "➕ *Add Custom Wallet*\n\nSend the Ethereum wallet address \\(0x\\.\\.\\.\\) of the trader you want to copy\\.\n\nThe address must be 42 characters starting with `0x`\\.": {
        "zh": "➕ *添加自定义钱包*\n\n发送您想跟单的交易员的以太坊钱包地址 \\(0x\\.\\.\\.\\)\\。\n\n地址必须是以 `0x` 开头的42个字符\\。",
        "fr": "➕ *Ajouter un wallet*\n\nEnvoyez l'adresse Ethereum \\(0x\\.\\.\\.\\) du trader à copier\\.\n\nL'adresse doit comporter 42 caractères commençant par `0x`\\.",
        "ar": "➕ *إضافة محفظة مخصصة*\n\nأرسل عنوان محفظة الإيثريوم \\(0x\\.\\.\\.\\) للمتداول الذي تريد نسخه\\.\n\nيجب أن يكون العنوان 42 حرفاً يبدأ بـ `0x`\\.",
        "ru": "➕ *Добавить кошелёк*\n\nОтправьте Ethereum\\-адрес \\(0x\\.\\.\\.\\) трейдера для копирования\\.\n\nАдрес должен содержать 42 символа, начинающихся с `0x`\\.",
        "ko": "➕ *커스텀 월렛 추가*\n\n카피할 트레이더의 이더리움 월렛 주소 \\(0x\\.\\.\\.\\)를 보내주세요\\.\n\n주소는 `0x`로 시작하는 42자여야 합니다\\.",
    },
    "➕ *Add Trader*\n\nSend the Ethereum wallet address \\(0x\\.\\.\\.\\) and an optional label separated by a space\\.": {
        "zh": "➕ *添加交易员*\n\n发送以太坊钱包地址 \\(0x\\.\\.\\.\\) 和可选标签，用空格分隔\\。",
        "fr": "➕ *Ajouter un trader*\n\nEnvoyez l'adresse Ethereum \\(0x\\.\\.\\.\\) et un label optionnel séparés par un espace\\.",
        "ar": "➕ *إضافة متداول*\n\nأرسل عنوان محفظة الإيثريوم \\(0x\\.\\.\\.\\) وتسمية اختيارية مفصولة بمسافة\\.",
        "ru": "➕ *Добавить трейдера*\n\nОтправьте Ethereum\\-адрес \\(0x\\.\\.\\.\\) и необязательный ярлык через пробел\\.",
        "ko": "➕ *트레이더 추가*\n\n이더리움 월렛 주소 \\(0x\\.\\.\\.\\)와 선택적 라벨을 공백으로 구분하여 보내주세요\\.",
    },
    "⚠️ Trader not found\\.": {
        "zh": "⚠️ 未找到交易员\\。",
        "fr": "⚠️ Trader introuvable\\.",
        "ar": "⚠️ لم يتم العثور على المتداول\\.",
        "ru": "⚠️ Трейдер не найден\\.",
        "ko": "⚠️ 트레이더를 찾을 수 없습니다\\.",
    },
    "⚠️ No setup in progress\\.": {
        "zh": "⚠️ 没有进行中的设置\\。",
        "fr": "⚠️ Aucune configuration en cours\\.",
        "ar": "⚠️ لا يوجد إعداد قيد التنفيذ\\.",
        "ru": "⚠️ Нет активной настройки\\.",
        "ko": "⚠️ 진행 중인 설정이 없습니다\\.",
    },
    "⚠️ No setup to confirm\\.": {
        "zh": "⚠️ 没有待确认的设置\\。",
        "fr": "⚠️ Aucune configuration à confirmer\\.",
        "ar": "⚠️ لا يوجد إعداد للتأكيد\\.",
        "ru": "⚠️ Нет настройки для подтверждения\\.",
        "ko": "⚠️ 확인할 설정이 없습니다\\.",
    },
    "⚠️ Admin access required\\.": {
        "zh": "⚠️ 需要管理员权限\\。",
        "fr": "⚠️ Accès administrateur requis\\.",
        "ar": "⚠️ يلزم الوصول كمسؤول\\.",
        "ru": "⚠️ Требуется доступ администратора\\.",
        "ko": "⚠️ 관리자 권한이 필요합니다\\.",
    },
    "⚙️ *Control Panel*": {
        "zh": "⚙️ *控制面板*",
        "fr": "⚙️ *Panneau de contrôle*",
        "ar": "⚙️ *لوحة التحكم*",
        "ru": "⚙️ *Панель управления*",
        "ko": "⚙️ *제어 패널*",
    },
    "🏆 *Your Nado Points Dashboard*": {
        "zh": "🏆 *你的 Nado 积分面板*",
        "fr": "🏆 *Votre tableau Points Nado*",
        "ar": "🏆 *لوحة نقاط Nado الخاصة بك*",
        "ru": "🏆 *Ваш дашборд баллов Nado*",
        "ko": "🏆 *내 Nado 포인트 대시보드*",
    },
    "🎯 *Nadobro Command Center*": {
        "zh": "🎯 *Nadobro 控制中心*",
        "fr": "🎯 *Centre de commande Nadobro*",
        "ar": "🎯 *مركز تحكم Nadobro*",
        "ru": "🎯 *Командный центр Nadobro*",
        "ko": "🎯 *Nadobro 커맨드 센터*",
    },
    "Your toolkit": {
        "zh": "你的工具箱",
        "fr": "Votre boîte à outils",
        "ar": "صندوق أدواتك",
        "ru": "Панель инструментов",
        "ko": "도구 모음",
    },
    "Status": {
        "zh": "状态",
        "fr": "Statut",
        "ar": "الحالة",
        "ru": "Статус",
        "ko": "상태",
    },
    "Trigger": {
        "zh": "触发条件",
        "fr": "Déclencheur",
        "ar": "المحفز",
        "ru": "Триггер",
        "ko": "트리거",
    },
    "Use this control panel for trading, portfolio, strategy lab, and risk settings\\.": {
        "zh": "使用此控制面板进行交易、资产管理、策略实验与风险设置\\.",
        "fr": "Utilisez ce panneau pour le trading, le portefeuille, le labo stratégie et les réglages de risque\\.",
        "ar": "استخدم لوحة التحكم هذه للتداول وإدارة المحفظة ومختبر الاستراتيجيات وإعدادات المخاطر\\.",
        "ru": "Используйте эту панель для торговли, портфеля, стратегий и настроек риска\\.",
        "ko": "이 패널에서 트레이딩, 포트폴리오, 전략, 리스크 설정을 사용할 수 있습니다\\.",
    },
    "🤖 *Nadobro Strategy Lab*": {
        "zh": "🤖 *Nadobro 策略实验室*",
        "fr": "🤖 *Lab Stratégie Nadobro*",
        "ar": "🤖 *مختبر استراتيجيات Nadobro*",
        "ru": "🤖 *Лаборатория стратегий Nadobro*",
        "ko": "🤖 *Nadobro 전략 랩*",
    },
    "🔔 *Alert Engine*\n\nManage your trigger alerts\\.": {
        "zh": "🔔 *提醒中心*\n\n管理你的价格提醒\\.",
        "fr": "🔔 *Moteur d'alertes*\n\nGérez vos alertes de déclenchement\\.",
        "ar": "🔔 *محرك التنبيهات*\n\nقم بإدارة تنبيهاتك\\.",
        "ru": "🔔 *Центр оповещений*\n\nУправляйте триггер\\-алертами\\.",
        "ko": "🔔 *알림 엔진*\n\n트리거 알림을 관리하세요\\.",
    },
    "⚠️ Something went wrong\\. Please try again\\.": {
        "zh": "⚠️ 出现错误\\，请重试\\.",
        "fr": "⚠️ Une erreur est survenue\\. Veuillez réessayer\\.",
        "ar": "⚠️ حدث خطأ\\. حاول مرة أخرى\\.",
        "ru": "⚠️ Что\\-то пошло не так\\. Попробуйте еще раз\\.",
        "ko": "⚠️ 문제가 발생했습니다\\. 다시 시도해 주세요\\.",
    },
    "Unknown action\\.": {
        "zh": "未知操作\\.",
        "fr": "Action inconnue\\.",
        "ar": "إجراء غير معروف\\.",
        "ru": "Неизвестное действие\\.",
        "ko": "알 수 없는 작업입니다\\.",
    },
    "⚠️ An error occurred\\. Please try again\\.": {
        "zh": "⚠️ 发生错误\\，请重试\\.",
        "fr": "⚠️ Une erreur est survenue\\. Veuillez réessayer\\.",
        "ar": "⚠️ حدث خطأ\\. حاول مرة أخرى\\.",
        "ru": "⚠️ Произошла ошибка\\. Попробуйте снова\\.",
        "ko": "⚠️ 오류가 발생했습니다\\. 다시 시도해 주세요\\.",
    },
    "Mode:": {
        "zh": "模式:",
        "fr": "Mode :",
        "ar": "الوضع:",
        "ru": "Режим:",
        "ko": "모드:",
    },
    "Step 1:": {
        "zh": "第 1 步:",
        "fr": "Étape 1 :",
        "ar": "الخطوة 1:",
        "ru": "Шаг 1:",
        "ko": "1단계:",
    },
    "Step 2:": {
        "zh": "第 2 步:",
        "fr": "Étape 2 :",
        "ar": "الخطوة 2:",
        "ru": "Шаг 2:",
        "ko": "2단계:",
    },
    "Yo what’s good, future Nado whale?! 👋💰\n\nWelcome to Nadobro — the best Telegram bot for trading Perps on Nado.\n\nWe’re giving you pro tools in the palm of your hand:\n• MM Bot (Grid + RGRID that prints)\n• Delta Neutral Bot (spot + 1-5x short = easy funding)\n• Volume Bot (farm leaderboards on autopilot)\n• AI chat: just type your trade ideas in English\n\nFirst, pick your language vibe:": {
        "zh": "Yo，未来的 Nado 巨鲸你好！👋💰\n\n欢迎来到 Nadobro —— 在 Nado 上交易永续合约的顶级 Telegram 机器人。\n\n我们把专业工具放进你的掌心：\n• MM Bot（Grid + RGRID，持续输出）\n• Delta Neutral Bot（现货 + 1-5x 空单，轻松吃资金费）\n• Volume Bot（自动冲榜）\n• AI 聊天：直接输入你的交易想法\n\n先选择你的语言：",
        "fr": "Salut, futur whale Nado ! 👋💰\n\nBienvenue sur Nadobro — le meilleur bot Telegram pour trader les Perps sur Nado.\n\nOn te met des outils pro dans la main :\n• MM Bot (Grid + RGRID qui envoie)\n• Delta Neutral Bot (spot + short 1-5x = funding simplifié)\n• Volume Bot (farm des leaderboards en automatique)\n• Chat IA : tape simplement tes idées de trade\n\nD'abord, choisis ta langue :",
        "ar": "يا نجم نادو القادم! 👋💰\n\nمرحبًا بك في Nadobro — أفضل بوت تيليجرام لتداول العقود الدائمة على Nado.\n\nنضع بين يديك أدوات احترافية:\n• MM Bot (Grid + RGRID)\n• Delta Neutral Bot (سبوت + شورت 1-5x = تمويل أسهل)\n• Volume Bot (جمع النقاط تلقائيًا)\n• دردشة AI: فقط اكتب أفكارك للتداول\n\nأولًا، اختر لغتك:",
        "ru": "Привет, будущий кит Nado! 👋💰\n\nДобро пожаловать в Nadobro — лучший Telegram-бот для торговли перпами на Nado.\n\nМы даем тебе профи-инструменты прямо в руки:\n• MM Bot (Grid + RGRID)\n• Delta Neutral Bot (спот + шорт 1-5x = проще забирать фандинг)\n• Volume Bot (фарм лидбордов на автопилоте)\n• AI-чат: просто пиши идеи для сделок\n\nСначала выбери язык:",
        "ko": "안녕하세요, 미래의 Nado 고래님! 👋💰\n\nNado 퍼프 거래를 위한 최고의 텔레그램 봇 Nadobro에 오신 것을 환영합니다.\n\n손안에서 바로 쓰는 프로 도구를 제공합니다:\n• MM Bot (Grid + RGRID)\n• Delta Neutral Bot (현물 + 1-5x 숏 = 쉬운 펀딩)\n• Volume Bot (리더보드 자동 운영)\n• AI 채팅: 거래 아이디어를 바로 입력하세요\n\n먼저 사용할 언어를 선택하세요:",
    },
    "🔥 Nadobro Activated! You’re in the squad 🔥\n\nWe run on Nado’s lightning CLOB with unified margin.\n\nBy tapping \"Let’s Get It\" you accept our Terms of Use & Privacy Policy.\n\n⚡ Security First (this is why we’re better):\nWe generate a secure Linked Signer for your default subaccount only.\nYou paste the 1CT private key into Nado Settings -> 1-Click Trading -> Advanced 1CT (1 tx, 5 seconds).\nYour main wallet key stays in your wallet. Revoke anytime. 100% self-custody.\n\nReady to start printing?": {
        "zh": "🔥 Nadobro 已激活！你已加入战队 🔥\n\n我们基于 Nado 的高速 CLOB 和统一保证金运行。\n\n点击“开始吧”即表示你同意我们的使用条款和隐私政策。\n\n⚡ 安全第一（这就是我们更强的原因）：\n我们只为你的默认子账户生成安全的 Linked Signer。\n把 PUBLIC 地址粘贴到 Nado 设置 -> 1-Click Trading（1 笔交易，5 秒完成）。\n你的私钥绝不会离开钱包。可随时撤销。100% 自托管。\n\n准备好开始了吗？",
        "fr": "🔥 Nadobro activé ! Tu es dans l'équipe 🔥\n\nNous tournons sur le CLOB ultra-rapide de Nado avec marge unifiée.\n\nEn appuyant sur \"C'est parti\", tu acceptes nos Conditions d'utilisation et notre Politique de confidentialité.\n\n⚡ Sécurité d'abord (voilà pourquoi on est meilleurs) :\nNous générons un Linked Signer sécurisé uniquement pour ton sous-compte par défaut.\nTu colles l'adresse PUBLIQUE dans les réglages Nado -> 1-Click Trading (1 tx, 5 secondes).\nTes clés privées ne quittent JAMAIS ton wallet. Révocation à tout moment. 100% self-custody.\n\nPrêt à démarrer ?",
        "ar": "🔥 تم تفعيل Nadobro! أنت ضمن الفريق 🔥\n\nنعمل على CLOB السريع من Nado مع هامش موحّد.\n\nبالضغط على \"هيا بنا\" فإنك توافق على شروط الاستخدام وسياسة الخصوصية.\n\n⚡ الأمان أولًا (وهذا سبب تميزنا):\nننشئ Linked Signer آمنًا لحسابك الفرعي الافتراضي فقط.\nالصق العنوان العام في إعدادات Nado -> 1-Click Trading (معاملة واحدة، 5 ثوانٍ).\nمفاتيحك الخاصة لا تغادر محفظتك أبدًا. يمكنك الإلغاء في أي وقت. حفظ ذاتي 100%.\n\nجاهز للانطلاق؟",
        "ru": "🔥 Nadobro активирован! Ты в команде 🔥\n\nМы работаем на молниеносном CLOB от Nado с единой маржой.\n\nНажимая \"Поехали\", ты принимаешь Условия использования и Политику конфиденциальности.\n\n⚡ Безопасность прежде всего (поэтому мы лучше):\nМы создаем защищенный Linked Signer только для твоего основного субаккаунта.\nВставь ПУБЛИЧНЫЙ адрес в настройках Nado -> 1-Click Trading (1 транзакция, 5 секунд).\nПриватные ключи НИКОГДА не покидают твой кошелек. Отозвать можно в любой момент. 100% self-custody.\n\nГотов стартовать?",
        "ko": "🔥 Nadobro 활성화 완료! 이제 팀에 합류했습니다 🔥\n\nNado의 초고속 CLOB와 통합 마진 환경에서 동작합니다.\n\n\"시작하기\"를 누르면 이용약관 및 개인정보 처리방침에 동의하게 됩니다.\n\n⚡ 보안 우선 (우리가 더 나은 이유):\n기본 서브계정용 보안 Linked Signer를 생성합니다.\nNado 설정 -> 1-Click Trading에 PUBLIC 주소를 붙여 넣으세요 (1회 트랜잭션, 5초).\n개인 키는 절대 지갑을 떠나지 않습니다. 언제든지 해제 가능. 100% 셀프 커스터디.\n\n시작할 준비가 되었나요?",
    },
    "⚠️ Wallet not initialized\\. Use /start first\\.": {
        "zh": "⚠️ 钱包尚未初始化\\。请先使用 /start\\。",
        "fr": "⚠️ Wallet non initialisé\\. Utilisez /start d'abord\\.",
        "ar": "⚠️ لم يتم تهيئة المحفظة بعد\\. استخدم /start أولًا\\.",
        "ru": "⚠️ Кошелек не инициализирован\\. Сначала используйте /start\\.",
        "ko": "⚠️ 월렛이 초기화되지 않았습니다\\. 먼저 /start를 사용하세요\\.",
    },
    "Could not fetch balance. Try again.": {
        "zh": "无法获取余额，请重试。",
        "fr": "Impossible de récupérer le solde. Réessayez.",
        "ar": "تعذّر جلب الرصيد. حاول مرة أخرى.",
        "ru": "Не удалось получить баланс. Попробуйте снова.",
        "ko": "잔액을 가져오지 못했습니다. 다시 시도하세요.",
    },
    "⚠️ Wallet not linked yet. Complete this quick setup to start trading.": {
        "zh": "⚠️ 钱包尚未绑定。请先完成这个快速设置以开始交易。",
        "fr": "⚠️ Wallet pas encore lié. Terminez cette configuration rapide pour commencer à trader.",
        "ar": "⚠️ المحفظة غير مرتبطة بعد. أكمل هذا الإعداد السريع لبدء التداول.",
        "ru": "⚠️ Кошелек еще не привязан. Завершите быструю настройку, чтобы начать торговать.",
        "ko": "⚠️ 월렛이 아직 연결되지 않았습니다. 빠른 설정을 완료한 뒤 거래를 시작하세요.",
    },
    "⚠️ Setup incomplete\\. Resume onboarding at ": {
        "zh": "⚠️ 设置未完成\\。请从以下步骤继续引导：",
        "fr": "⚠️ Configuration incomplète\\. Reprenez l'onboarding à l'étape ",
        "ar": "⚠️ الإعداد غير مكتمل\\. تابع الإعداد من خطوة ",
        "ru": "⚠️ Настройка не завершена\\. Продолжите онбординг с шага ",
        "ko": "⚠️ 설정이 완료되지 않았습니다\\. 다음 단계부터 온보딩을 재개하세요: ",
    },
    "↩️ Returned to home\\.": {
        "zh": "↩️ 已返回首页\\。",
        "fr": "↩️ Retour à l'accueil\\.",
        "ar": "↩️ تمت العودة إلى الصفحة الرئيسية\\.",
        "ru": "↩️ Возврат на главную\\.",
        "ko": "↩️ 홈으로 돌아왔습니다\\.",
    },
    "Use the menu for your next action\\.": {
        "zh": "请使用菜单执行下一步操作\\。",
        "fr": "Utilisez le menu pour votre prochaine action\\.",
        "ar": "استخدم القائمة للإجراء التالي\\.",
        "ru": "Используйте меню для следующего действия\\.",
        "ko": "다음 작업은 메뉴를 사용하세요\\.",
    },
    "⚠️ Unknown action\\. Please try again\\.": {
        "zh": "⚠️ 未知操作\\。请重试\\。",
        "fr": "⚠️ Action inconnue\\. Veuillez réessayer\\.",
        "ar": "⚠️ إجراء غير معروف\\. حاول مرة أخرى\\.",
        "ru": "⚠️ Неизвестное действие\\. Попробуйте снова\\.",
        "ko": "⚠️ 알 수 없는 작업입니다\\. 다시 시도해 주세요\\.",
    },
    "Type `confirm` to close all positions or `cancel` to discard\\.": {
        "zh": "输入 `confirm` 以平掉全部仓位，或输入 `cancel` 取消\\。",
        "fr": "Tapez `confirm` pour fermer toutes les positions ou `cancel` pour annuler\\.",
        "ar": "اكتب `confirm` لإغلاق كل المراكز أو `cancel` للإلغاء\\.",
        "ru": "Введите `confirm`, чтобы закрыть все позиции, или `cancel`, чтобы отменить\\.",
        "ko": "모든 포지션을 닫으려면 `confirm`, 취소하려면 `cancel`을 입력하세요\\.",
    },
    "I can place this trade from text, but I need a bit more info\\.\n\nMissing: ": {
        "zh": "我可以根据文本下单，但还需要更多信息\\。\n\n缺少：",
        "fr": "Je peux placer ce trade depuis le texte, mais il me manque encore quelques infos\\.\n\nManquant : ",
        "ar": "يمكنني تنفيذ هذه الصفقة من النص، لكن أحتاج بعض المعلومات الإضافية\\.\n\nالمفقود: ",
        "ru": "Я могу выставить эту сделку по тексту, но мне нужно немного больше данных\\.\n\nНе хватает: ",
        "ko": "텍스트로 이 거래를 실행할 수 있지만, 정보가 조금 더 필요합니다\\.\n\n누락 항목: ",
    },
    "Example: `buy 0\\.01 BTC 5x market` or `sell 0\\.2 ETH limit 3200`": {
        "zh": "示例：`buy 0\\.01 BTC 5x market` 或 `sell 0\\.2 ETH limit 3200`",
        "fr": "Exemple : `buy 0\\.01 BTC 5x market` ou `sell 0\\.2 ETH limit 3200`",
        "ar": "مثال: `buy 0\\.01 BTC 5x market` أو `sell 0\\.2 ETH limit 3200`",
        "ru": "Пример: `buy 0\\.01 BTC 5x market` или `sell 0\\.2 ETH limit 3200`",
        "ko": "예시: `buy 0\\.01 BTC 5x market` 또는 `sell 0\\.2 ETH limit 3200`",
    },
    "Type `confirm` to execute or `cancel` to discard\\.": {
        "zh": "输入 `confirm` 执行，或输入 `cancel` 取消\\。",
        "fr": "Tapez `confirm` pour exécuter ou `cancel` pour annuler\\.",
        "ar": "اكتب `confirm` للتنفيذ أو `cancel` للإلغاء\\.",
        "ru": "Введите `confirm` для выполнения или `cancel` для отмены\\.",
        "ko": "실행하려면 `confirm`, 취소하려면 `cancel`을 입력하세요\\.",
    },
    "⏸ Trading is temporarily paused by admin\\.": {
        "zh": "⏸ 交易已被管理员暂停\\。",
        "fr": "⏸ Le trading est temporairement suspendu par l'admin\\.",
        "ar": "⏸ التداول متوقف مؤقتًا بقرار من المشرف\\.",
        "ru": "⏸ Торговля временно приостановлена администратором\\.",
        "ko": "⏸ 관리자에 의해 거래가 일시 중지되었습니다\\.",
    },
    "Which market is that for? Nothing was changed\\. Name the coin, like *set SL on ETH at 3400*\\.": {
        "zh": "这是针对哪个市场？未做任何更改\\。请写明币种，例如 *set SL on ETH at 3400*\\。",
        "fr": "Pour quel marché ? Rien n'a été modifié\\. Indiquez la crypto, par exemple *set SL on ETH at 3400*\\.",
        "ar": "لأي سوق؟ لم يتغير أي شيء\\. اذكر العملة، مثل *set SL on ETH at 3400*\\.",
        "ru": "Для какого рынка? Ничего не изменено\\. Укажите монету, например *set SL on ETH at 3400*\\.",
        "ko": "어느 마켓인가요? 변경된 것은 없습니다\\. 코인을 함께 적어 주세요\\. 예: *set SL on ETH at 3400*",
    },
    "I can't tell how much to close, so nothing was closed\\. Give the amount in coins, like *close 0\\.5 ETH*\\. To close all of it, send *close ETH*\\.": {
        "zh": "无法判断要平多少仓，因此未平仓\\。请用币的数量说明，例如 *close 0\\.5 ETH*\\。如需全部平仓，请发送 *close ETH*\\。",
        "fr": "Je ne sais pas quelle quantité fermer, donc rien n'a été fermé\\. Indiquez la quantité en crypto, par exemple *close 0\\.5 ETH*\\. Pour tout fermer, envoyez *close ETH*\\.",
        "ar": "لا أستطيع تحديد الكمية المطلوب إغلاقها، لذلك لم يُغلق شيء\\. اذكر الكمية بعدد العملات، مثل *close 0\\.5 ETH*\\. لإغلاق المركز بالكامل أرسل *close ETH*\\.",
        "ru": "Непонятно, сколько закрыть, поэтому ничего не закрыто\\. Укажите количество в монетах, например *close 0\\.5 ETH*\\. Чтобы закрыть всё, отправьте *close ETH*\\.",
        "ko": "얼마나 청산할지 알 수 없어 아무것도 청산하지 않았습니다\\. 코인 수량으로 적어 주세요\\. 예: *close 0\\.5 ETH*\\. 전부 청산하려면 *close ETH*를 보내세요\\.",
    },
    "I can place this trade from text, but I need a bit more info\\.": {
        "zh": "我可以根据文本下单，但还需要更多信息\\。",
        "fr": "Je peux placer ce trade depuis le texte, mais il me manque encore quelques infos\\.",
        "ar": "يمكنني تنفيذ هذه الصفقة من النص، لكن أحتاج بعض المعلومات الإضافية\\.",
        "ru": "Я могу выставить эту сделку по тексту, но мне нужно немного больше данных\\.",
        "ko": "텍스트로 이 거래를 실행할 수 있지만, 정보가 조금 더 필요합니다\\.",
    },
    # PREVIEW-NETWORK-BIND refusals (handlers/network_guard.py). Plain text, no
    # parse mode; {built}/{current} are TESTNET / MAINNET.
    "⚠️ This trade was prepared on {built}; you're now on {current}. Nothing was sent. Start again.": {
        "zh": "⚠️ 这笔交易是在 {built} 上准备的；您现在在 {current}。未发送任何内容。请重新开始。",
        "fr": "⚠️ Ce trade a été préparé sur {built} ; vous êtes maintenant sur {current}. Rien n'a été envoyé. Recommencez.",
        "ar": "⚠️ تم إعداد هذه الصفقة على {built}؛ أنت الآن على {current}. لم يتم إرسال أي شيء. ابدأ من جديد.",
        "ru": "⚠️ Эта сделка была подготовлена в {built}, а сейчас вы в {current}. Ничего не отправлено. Начните заново.",
        "ko": "⚠️ 이 거래는 {built}에서 준비되었지만 현재 {current}에 있습니다. 아무것도 전송되지 않았습니다. 다시 시작하세요.",
    },
    "⚠️ This was prepared on {built}; you're now on {current}. Nothing was sent. Start again.": {
        "zh": "⚠️ 此操作是在 {built} 上准备的；您现在在 {current}。未发送任何内容。请重新开始。",
        "fr": "⚠️ Ceci a été préparé sur {built} ; vous êtes maintenant sur {current}. Rien n'a été envoyé. Recommencez.",
        "ar": "⚠️ تم إعداد هذا على {built}؛ أنت الآن على {current}. لم يتم إرسال أي شيء. ابدأ من جديد.",
        "ru": "⚠️ Это было подготовлено в {built}, а сейчас вы в {current}. Ничего не отправлено. Начните заново.",
        "ko": "⚠️ 이 작업은 {built}에서 준비되었지만 현재 {current}에 있습니다. 아무것도 전송되지 않았습니다. 다시 시작하세요.",
    },
    "⚠️ This confirmation is out of date. Nothing was sent. Start again.": {
        "zh": "⚠️ 此确认已过期。未发送任何内容。请重新开始。",
        "fr": "⚠️ Cette confirmation n'est plus valide. Rien n'a été envoyé. Recommencez.",
        "ar": "⚠️ هذا التأكيد لم يعد صالحًا. لم يتم إرسال أي شيء. ابدأ من جديد.",
        "ru": "⚠️ Это подтверждение устарело. Ничего не отправлено. Начните заново.",
        "ko": "⚠️ 이 확인은 만료되었습니다. 아무것도 전송되지 않았습니다. 다시 시작하세요.",
    },
    "⚠️ Couldn't check which network you're on (testnet or mainnet). Nothing was sent. Try again.": {
        "zh": "⚠️ 无法确认您当前所在的网络（testnet 或 mainnet）。未发送任何内容。请重试。",
        "fr": "⚠️ Impossible de vérifier sur quel réseau vous êtes (testnet ou mainnet). Rien n'a été envoyé. Réessayez.",
        "ar": "⚠️ تعذّر التحقق من الشبكة التي تستخدمها (testnet أو mainnet). لم يتم إرسال أي شيء. حاول مرة أخرى.",
        "ru": "⚠️ Не удалось проверить, в какой сети вы находитесь (testnet или mainnet). Ничего не отправлено. Попробуйте ещё раз.",
        "ko": "⚠️ 현재 네트워크(testnet 또는 mainnet)를 확인할 수 없습니다. 아무것도 전송되지 않았습니다. 다시 시도하세요.",
    },
    "Invalid number. Try again\\.": {
        "zh": "数字无效，请重试\\。",
        "fr": "Nombre invalide. Réessayez\\.",
        "ar": "رقم غير صالح. حاول مرة أخرى\\.",
        "ru": "Неверное число. Попробуйте снова\\.",
        "ko": "잘못된 숫자입니다. 다시 시도하세요\\.",
    },
    "Alert Triggered!": {
        "zh": "提醒已触发！",
        "fr": "Alerte déclenchée !",
        "ar": "تم تفعيل التنبيه!",
        "ru": "Оповещение сработало!",
        "ko": "알림이 발생했습니다!",
    },
    "not set": {
        "zh": "未设置",
        "fr": "non défini",
        "ar": "غير محدد",
        "ru": "не задано",
        "ko": "미설정",
    },
    "🛑 Stop-loss executed for": {
        "zh": "🛑 已执行止损:",
        "fr": "🛑 Stop-loss exécuté pour",
        "ar": "🛑 تم تنفيذ وقف الخسارة لـ",
        "ru": "🛑 Стоп-лосс исполнен для",
        "ko": "🛑 손절 실행 완료:",
    },
    "⚠️ Stop-loss trigger failed for": {
        "zh": "⚠️ 止损触发失败:",
        "fr": "⚠️ Déclenchement du stop-loss échoué pour",
        "ar": "⚠️ فشل تفعيل وقف الخسارة لـ",
        "ru": "⚠️ Срабатывание стоп-лосса не удалось для",
        "ko": "⚠️ 손절 트리거 실패:",
    },
    "Trigger": {
        "zh": "触发价",
        "fr": "Déclencheur",
        "ar": "المُحفّز",
        "ru": "Триггер",
        "ko": "트리거",
    },
    "Mark": {
        "zh": "标记价",
        "fr": "Mark",
        "ar": "سعر العلامة",
        "ru": "Марк",
        "ko": "마크",
    },
    "Reason": {
        "zh": "原因",
        "fr": "Raison",
        "ar": "السبب",
        "ru": "Причина",
        "ko": "이유",
    },
    "Strategy loop started on": {
        "zh": "策略循环已在以下网络启动:",
        "fr": "Boucle de stratégie démarrée sur",
        "ar": "بدأت حلقة الاستراتيجية على",
        "ru": "Цикл стратегии запущен в сети",
        "ko": "전략 루프 시작:",
    },
    "Delta Neutral stopped and auto-closed due to maintenance pause.": {
        "zh": "Delta Neutral 因维护暂停而自动停止并平仓。",
        "fr": "Delta Neutral arrêté et automatiquement fermé pour maintenance.",
        "ar": "تم إيقاف Delta Neutral وإغلاقه تلقائيًا بسبب توقف الصيانة.",
        "ru": "Delta Neutral остановлен и автоматически закрыт из-за паузы на обслуживание.",
        "ko": "유지보수 중단으로 Delta Neutral이 자동 중지 및 종료되었습니다.",
    },
    "but auto-close cleanup failed. Please close manually and check open orders.": {
        "zh": "但自动平仓清理失败。请手动关闭并检查未成交订单。",
        "fr": "mais le nettoyage automatique a échoué. Fermez manuellement et vérifiez les ordres ouverts.",
        "ar": "لكن التنظيف التلقائي فشل. أغلق يدويًا وتحقق من الأوامر المفتوحة.",
        "ru": "но автоматическая очистка не удалась. Закройте вручную и проверьте открытые ордера.",
        "ko": "자동 종료 정리에 실패했습니다. 수동으로 닫고 미체결 주문을 확인하세요.",
    },
    "consecutive cycle errors.": {
        "zh": "连续周期错误。",
        "fr": "erreurs de cycle consécutives.",
        "ar": "أخطاء دورات متتالية.",
        "ru": "последовательных ошибок цикла.",
        "ko": "연속 사이클 오류.",
    },
    "health alert on": {
        "zh": "健康警报:",
        "fr": "alerte santé sur",
        "ar": "تنبيه صحة على",
        "ru": "предупреждение о здоровье на",
        "ko": "상태 경고:",
    },
    "Still scanning,": {
        "zh": "仍在扫描，",
        "fr": "Toujours en analyse,",
        "ar": "لا يزال يفحص،",
        "ru": "Все еще сканирует,",
        "ko": "계속 스캔 중,",
    },
    "cycles run.": {
        "zh": "个周期已运行。",
        "fr": "cycles exécutés.",
        "ar": "دورات تم تشغيلها.",
        "ru": "циклов выполнено.",
        "ko": "사이클 완료.",
    },
    "Confidence:": {
        "zh": "信心值:",
        "fr": "Confiance :",
        "ar": "الثقة:",
        "ru": "Уверенность:",
        "ko": "신뢰도:",
    },
    "Next scan in": {
        "zh": "下次扫描在",
        "fr": "Prochain scan dans",
        "ar": "الفحص التالي خلال",
        "ru": "Следующее сканирование через",
        "ko": "다음 스캔:",
    },
    "completed on": {
        "zh": "已完成于",
        "fr": "terminé sur",
        "ar": "مكتمل على",
        "ru": "завершен в",
        "ko": "완료:",
    },
    "SL hit": {
        "zh": "止损触发",
        "fr": "SL atteint",
        "ar": "SL فُعّل",
        "ru": "SL сработал",
        "ko": "SL 도달",
    },
    "TP hit": {
        "zh": "止盈触发",
        "fr": "TP atteint",
        "ar": "TP فُعّل",
        "ru": "TP сработал",
        "ko": "TP 도달",
    },
    "target reached on": {
        "zh": "目标达成于",
        "fr": "cible atteinte sur",
        "ar": "تم بلوغ الهدف على",
        "ru": "цель достигнута на",
        "ko": "목표 도달:",
    },
    "but full cleanup failed. Please close remaining exposure on Nado.": {
        "zh": "但完全清理失败。请在 Nado 上手动关闭剩余头寸。",
        "fr": "mais le nettoyage complet a échoué. Fermez l'exposition restante sur Nado.",
        "ar": "لكن التنظيف الكامل فشل. أغلق التعرض المتبقي على Nado.",
        "ru": "но полная очистка не удалась. Закройте оставшуюся экспозицию на Nado.",
        "ko": "전체 정리에 실패했습니다. Nado에서 남은 익스포저를 종료하세요.",
    },
    "stopped on": {
        "zh": "已停止于",
        "fr": "arrêté sur",
        "ar": "متوقف على",
        "ru": "остановлен в",
        "ko": "중지됨:",
    },
    "active mode changed to": {
        "zh": "活跃模式已切换为",
        "fr": "mode actif changé en",
        "ar": "تم تغيير الوضع النشط إلى",
        "ru": "активный режим изменен на",
        "ko": "활성 모드 변경:",
    },
    "mode.": {
        "zh": "模式。",
        "fr": "mode.",
        "ar": "الوضع.",
        "ru": "режим.",
        "ko": "모드.",
    },
    "Stopped on {network} before switching: {items}": {
        "zh": "切换前已在 {network} 上停止：{items}",
        "fr": "Arrêté sur {network} avant le changement : {items}",
        "ar": "تم الإيقاف على {network} قبل التبديل: {items}",
        "ru": "Остановлено в {network} перед переключением: {items}",
        "ko": "전환 전에 {network}에서 중지됨: {items}",
    },
    "Still running on {network} (unaffected by the switch): {items}": {
        "zh": "仍在 {network} 上运行（不受切换影响）：{items}",
        "fr": "Toujours actif sur {network} (non affecté par le changement) : {items}",
        "ar": "لا يزال يعمل على {network} (غير متأثر بالتبديل): {items}",
        "ru": "Продолжает работать в {network} (переключение не затрагивает): {items}",
        "ko": "{network}에서 계속 실행 중(전환의 영향 없음): {items}",
    },
    "Network not switched — you are still on {network}. Not confirmed stopped:": {
        "zh": "网络未切换——你仍在 {network}。以下项目未能确认停止：",
        "fr": "Réseau non changé — vous êtes toujours sur {network}. Arrêt non confirmé :",
        "ar": "لم يتم تبديل الشبكة — ما زلت على {network}. لم يتم تأكيد إيقاف:",
        "ru": "Сеть не переключена — вы всё ещё в {network}. Остановка не подтверждена:",
        "ko": "네트워크가 전환되지 않았습니다 — 아직 {network}에 있습니다. 중지가 확인되지 않은 항목:",
    },
    "Try again in a moment (the venue may be rate-limited), or use Stop, /stop_all or /desk while on {network}.": {
        "zh": "请稍后重试（交易所可能正在限流），或在 {network} 上使用 Stop、/stop_all 或 /desk。",
        "fr": "Réessayez dans un instant (la plateforme limite peut-être les requêtes), ou utilisez Stop, /stop_all ou /desk sur {network}.",
        "ar": "حاول مرة أخرى بعد لحظة (قد تكون المنصة تحدّ من الطلبات)، أو استخدم Stop أو /stop_all أو /desk أثناء وجودك على {network}.",
        "ru": "Повторите через минуту (биржа может ограничивать запросы) или используйте Stop, /stop_all или /desk в {network}.",
        "ko": "잠시 후 다시 시도하세요(거래소 요청 제한일 수 있음). 또는 {network}에서 Stop, /stop_all 또는 /desk를 사용하세요.",
    },
    "Check {network} for a position that may still be open: {items}": {
        "zh": "请检查 {network} 上可能仍未平仓的仓位：{items}",
        "fr": "Vérifiez sur {network} une position qui pourrait encore être ouverte : {items}",
        "ar": "تحقّق على {network} من مركز قد يكون ما زال مفتوحاً: {items}",
        "ru": "Проверьте в {network} позицию, которая может быть ещё открыта: {items}",
        "ko": "{network}에서 아직 열려 있을 수 있는 포지션을 확인하세요: {items}",
    },
    "Already stopped on {network}: {items}": {
        "zh": "已在 {network} 上停止：{items}",
        "fr": "Déjà arrêté sur {network} : {items}",
        "ar": "تم الإيقاف بالفعل على {network}: {items}",
        "ru": "Уже остановлено в {network}: {items}",
        "ko": "{network}에서 이미 중지됨: {items}",
    },
    "Could not save the network change — you are still on {network}. Try again.": {
        "zh": "无法保存网络切换——你仍在 {network}。请重试。",
        "fr": "Impossible d'enregistrer le changement de réseau — vous êtes toujours sur {network}. Réessayez.",
        "ar": "تعذّر حفظ تغيير الشبكة — ما زلت على {network}. حاول مرة أخرى.",
        "ru": "Не удалось сохранить смену сети — вы всё ещё в {network}. Попробуйте снова.",
        "ko": "네트워크 변경을 저장하지 못했습니다 — 아직 {network}에 있습니다. 다시 시도하세요.",
    },
    "desk plan {name}": {
        "zh": "Desk 计划 {name}",
        "fr": "plan Desk {name}",
        "ar": "خطة Desk {name}",
        "ru": "план Desk {name}",
        "ko": "Desk 플랜 {name}",
    },
    "⚠️ Desk: {reason} is hit on {product}, but a strategy or copy of yours holds the opposite side there, so your account has no position left to reduce. The plan stays on and closes its part as soon as there is one. Cancel it from the Desk if you do not want that.": {
        "zh": "⚠️ Desk：{product} 已触发 {reason}，但您的策略或跟单在该市场持有相反方向，账户没有可减少的仓位。计划继续有效，一旦有仓位可平，就会平掉它的部分。如不需要，请在 Desk 中取消。",
        "fr": "⚠️ Desk : {reason} est atteint sur {product}, mais une de vos stratégies ou copies y tient le sens opposé, donc votre compte n'a plus de position à réduire. Le plan reste actif et fermera sa part dès qu'il y en aura une. Annulez-le depuis le Desk si vous ne le souhaitez pas.",
        "ar": "⚠️ Desk: تم بلوغ {reason} على {product}، لكن إحدى استراتيجياتك أو نسخك تحمل الاتجاه المعاكس هناك، لذلك لا يوجد في حسابك مركز يمكن تقليصه. تبقى الخطة فعّالة وستغلق حصتها فور توفر مركز. ألغِها من Desk إذا كنت لا تريد ذلك.",
        "ru": "⚠️ Desk: сработал {reason} по {product}, но ваша стратегия или копия держит там противоположную сторону, поэтому на счёте нет позиции, которую можно уменьшить. План остаётся активным и закроет свою часть, как только она появится. Если это не нужно, отмените его в Desk.",
        "ko": "⚠️ Desk: {product}에서 {reason} 조건에 도달했지만, 회원님의 전략 또는 카피가 반대 방향을 보유하고 있어 계정에 줄일 포지션이 없습니다. 플랜은 계속 유지되며, 줄일 포지션이 생기는 즉시 해당 몫을 청산합니다. 원하지 않으면 Desk에서 취소하세요.",
    },
    "copy of {trader}": {
        "zh": "跟单 {trader}",
        "fr": "copie de {trader}",
        "ar": "نسخ {trader}",
        "ru": "копирование {trader}",
        "ko": "{trader} 카피",
    },
    "stop-loss on {product}": {
        "zh": "{product} 止损",
        "fr": "stop-loss sur {product}",
        "ar": "وقف الخسارة على {product}",
        "ru": "стоп-лосс по {product}",
        "ko": "{product} 손절",
    },
    "is": {
        "zh": "是",
        "fr": "est",
        "ar": "هو",
        "ru": "равно",
        "ko": "은(는)",
    },
    "I couldn't generate an answer. Please try again.": {
        "zh": "我无法生成回答，请再试一次。",
        "fr": "Je n'ai pas pu générer de réponse. Veuillez réessayer.",
        "ar": "لم أتمكن من إنشاء إجابة. حاول مرة أخرى.",
        "ru": "Не удалось сгенерировать ответ. Попробуйте снова.",
        "ko": "답변을 생성하지 못했습니다. 다시 시도해 주세요.",
    },
    "X/Twitter search needs my xAI connection, and it's not set up right now. Hit me with a different question!": {
        "zh": "X/Twitter 搜索需要 xAI 连接，目前尚未设置。请换个问题试试！",
        "fr": "La recherche X/Twitter nécessite ma connexion xAI qui n'est pas configurée. Posez-moi une autre question !",
        "ar": "بحث X/Twitter يحتاج اتصال xAI غير متوفر حاليًا. جرّب سؤالًا آخر!",
        "ru": "Для поиска в X/Twitter нужно подключение xAI, которое сейчас не настроено. Задайте другой вопрос!",
        "ko": "X/Twitter 검색에는 xAI 연결이 필요하지만 현재 설정되지 않았습니다. 다른 질문을 해주세요!",
    },
    "Budget:": {
        "zh": "预算:",
        "fr": "Budget :",
        "ar": "الميزانية:",
        "ru": "Бюджет:",
        "ko": "예산:",
    },
    "Min Confidence:": {
        "zh": "最低信心值:",
        "fr": "Confiance min. :",
        "ar": "الحد الأدنى للثقة:",
        "ru": "Мин. уверенность:",
        "ko": "최소 신뢰도:",
    },
    "Max Leverage:": {
        "zh": "最大杠杆:",
        "fr": "Levier max :",
        "ar": "أقصى رافعة:",
        "ru": "Макс. плечо:",
        "ko": "최대 레버리지:",
    },
    "Max Positions:": {
        "zh": "最大持仓数:",
        "fr": "Positions max :",
        "ar": "أقصى عدد مراكز:",
        "ru": "Макс. позиций:",
        "ko": "최대 포지션:",
    },
    "Max Loss:": {
        "zh": "最大亏损:",
        "fr": "Perte max :",
        "ar": "أقصى خسارة:",
        "ru": "Макс. убыток:",
        "ko": "최대 손실:",
    },
    "Status:": {
        "zh": "状态:",
        "fr": "Statut :",
        "ar": "الحالة:",
        "ru": "Статус:",
        "ko": "상태:",
    },
    "Cycles:": {
        "zh": "周期数:",
        "fr": "Cycles :",
        "ar": "الدورات:",
        "ru": "Циклов:",
        "ko": "사이클:",
    },
    "Exposure:": {
        "zh": "暴露:",
        "fr": "Exposition :",
        "ar": "التعرض:",
        "ru": "Экспозиция:",
        "ko": "노출:",
    },
    "Remaining:": {
        "zh": "剩余:",
        "fr": "Restant :",
        "ar": "المتبقي:",
        "ru": "Осталось:",
        "ko": "잔여:",
    },
    "Positions:": {
        "zh": "持仓:",
        "fr": "Positions :",
        "ar": "المراكز:",
        "ru": "Позиции:",
        "ko": "포지션:",
    },
    "Utilization:": {
        "zh": "利用率:",
        "fr": "Utilisation :",
        "ar": "الاستخدام:",
        "ru": "Использование:",
        "ko": "활용도:",
    },
    "Last error:": {
        "zh": "最后错误:",
        "fr": "Dernière erreur :",
        "ar": "آخر خطأ:",
        "ru": "Последняя ошибка:",
        "ko": "마지막 오류:",
    },
    "Side:": {
        "zh": "方向:",
        "fr": "Côté :",
        "ar": "الجهة:",
        "ru": "Сторона:",
        "ko": "방향:",
    },
    "Product:": {
        "zh": "产品:",
        "fr": "Produit :",
        "ar": "المنتج:",
        "ru": "Продукт:",
        "ko": "상품:",
    },
    "Leverage:": {
        "zh": "杠杆:",
        "fr": "Levier :",
        "ar": "الرافعة:",
        "ru": "Плечо:",
        "ko": "레버리지:",
    },
    "Size:": {
        "zh": "大小:",
        "fr": "Taille :",
        "ar": "الحجم:",
        "ru": "Размер:",
        "ko": "수량:",
    },
    "🔥 You're in!\n\nBy tapping **\"Let's Get It\"** you accept the Terms of Use & Privacy Policy.\n\n🔐 How it works:\nWe generate a secure 1CT signing key for your account. Your main wallet keys are never touched. Revoke anytime.\n\nReady?": {
        "zh": "🔥 欢迎加入！\n\n点击 **\"开始吧\"** 即表示您接受使用条款和隐私政策。\n\n🔐 工作原理：\n我们为您的账户生成一个安全的 1CT 签名密钥。您的主钱包密钥不会被触及，随时可撤销。\n\n准备好了吗？",
        "fr": "🔥 Vous êtes inscrit !\n\n En appuyant sur **\"C'est parti\"** vous acceptez les Conditions d'utilisation et la Politique de confidentialité.\n\n🔐 Comment ça marche :\nNous générons une clé de signature 1CT sécurisée pour votre compte. Vos clés principales ne sont jamais touchées. Révocable à tout moment.\n\nPrêt ?",
        "ar": "🔥 مرحبًا بك!\n\nبالضغط على **\"هيا بنا\"** أنت توافق على شروط الاستخدام وسياسة الخصوصية.\n\n🔐 كيف يعمل:\nنقوم بإنشاء مفتاح توقيع 1CT آمن لحسابك. مفاتيح محفظتك الرئيسية لا تُمس أبدًا. يمكنك الإلغاء في أي وقت.\n\nهل أنت جاهز؟",
        "ru": "🔥 Вы в деле!\n\nНажимая **\"Поехали\"**, вы принимаете Условия использования и Политику конфиденциальности.\n\n🔐 Как это работает:\nМы генерируем безопасный ключ подписи 1CT для вашего аккаунта. Ваши основные ключи кошелька не затрагиваются. Отзовите в любой момент.\n\nГотовы?",
        "ko": "🔥 가입 완료!\n\n**\"시작하기\"** 를 탭하면 이용약관 및 개인정보 보호정책에 동의하게 됩니다.\n\n🔐 작동 방식:\n계정에 안전한 1CT 서명 키를 생성합니다. 메인 지갑 키는 절대 건드리지 않습니다. 언제든 취소 가능합니다.\n\n준비되셨나요?",
    },
    "🤖 Nadobro Command Center online.\n\nSelect a module below to trade, monitor, and run strategy automation.": {
        "zh": "🤖 Nadobro 指挥中心已上线。\n\n选择下方模块进行交易、监控和运行策略自动化。",
        "fr": "🤖 Centre de commande Nadobro en ligne.\n\nSélectionnez un module ci-dessous pour trader, surveiller et lancer l'automatisation de stratégies.",
        "ar": "🤖 مركز قيادة Nadobro متصل.\n\nاختر وحدة أدناه للتداول والمراقبة وتشغيل أتمتة الاستراتيجية.",
        "ru": "🤖 Командный центр Nadobro онлайн.\n\nВыберите модуль ниже для торговли, мониторинга и автоматизации стратегий.",
        "ko": "🤖 Nadobro 커맨드 센터 온라인.\n\n아래 모듈을 선택하여 거래, 모니터링 및 전략 자동화를 실행하세요.",
    },
    "Network:": {
        "zh": "网络:",
        "fr": "Réseau :",
        "ar": "الشبكة:",
        "ru": "Сеть:",
        "ko": "네트워크:",
    },
    "Strategy:": {
        "zh": "策略:",
        "fr": "Stratégie :",
        "ar": "الاستراتيجية:",
        "ru": "Стратегия:",
        "ko": "전략:",
    },
    "RUNNING": {
        "zh": "运行中",
        "fr": "EN COURS",
        "ar": "قيد التشغيل",
        "ru": "ЗАПУЩЕНА",
        "ko": "실행 중",
    },
    "Funding:": {
        "zh": "资金:",
        "fr": "Financement :",
        "ar": "التمويل:",
        "ru": "Финансирование:",
        "ko": "자금:",
    },
    "Stopped:": {
        "zh": "已停止:",
        "fr": "Arrêté :",
        "ar": "متوقف:",
        "ru": "Остановлено:",
        "ko": "중지됨:",
    },
    "Mode:": {
        "zh": "模式:",
        "fr": "Mode :",
        "ar": "الوضع:",
        "ru": "Режим:",
        "ko": "모드:",
    },
    "Cycles:": {
        "zh": "周期:",
        "fr": "Cycles :",
        "ar": "الدورات:",
        "ru": "Циклы:",
        "ko": "사이클:",
    },
    "Interval:": {
        "zh": "间隔:",
        "fr": "Intervalle :",
        "ar": "الفترة:",
        "ru": "Интервал:",
        "ko": "간격:",
    },
    "Last:": {
        "zh": "最近:",
        "fr": "Dernier :",
        "ar": "الأخير:",
        "ru": "Последнее:",
        "ko": "최근:",
    },
    "Trades:": {
        "zh": "交易数:",
        "fr": "Trades :",
        "ar": "الصفقات:",
        "ru": "Сделки:",
        "ko": "거래:",
    },
    "Open Positions:": {
        "zh": "持仓数:",
        "fr": "Positions ouvertes :",
        "ar": "المراكز المفتوحة:",
        "ru": "Открытые позиции:",
        "ko": "오픈 포지션:",
    },
    "Unrealized PnL:": {
        "zh": "未实现盈亏:",
        "fr": "PnL non réalisé :",
        "ar": "الأرباح/الخسائر غير المحققة:",
        "ru": "Нереализованный PnL:",
        "ko": "미실현 PnL:",
    },
    "Volume:": {
        "zh": "成交量:",
        "fr": "Volume :",
        "ar": "الحجم:",
        "ru": "Объем:",
        "ko": "거래량:",
    },
    "Realized PnL:": {
        "zh": "已实现盈亏:",
        "fr": "PnL réalisé :",
        "ar": "الأرباح/الخسائر المحققة:",
        "ru": "Реализованный PnL:",
        "ko": "실현 PnL:",
    },
    "Win Rate:": {
        "zh": "胜率:",
        "fr": "Taux de réussite :",
        "ar": "نسبة الربح:",
        "ru": "Процент побед:",
        "ko": "승률:",
    },
    "⚠️ Invalid format\\. Use: `above 100000` or `below 90000`": {
        "zh": "⚠️ 格式无效\\. 使用: `above 100000` 或 `below 90000`",
        "fr": "⚠️ Format invalide\\. Utilisez : `above 100000` ou `below 90000`",
        "ar": "⚠️ تنسيق غير صالح\\. استخدم: `above 100000` أو `below 90000`",
        "ru": "⚠️ Неверный формат\\. Используйте: `above 100000` или `below 90000`",
        "ko": "⚠️ 형식이 잘못되었습니다\\. 사용법: `above 100000` 또는 `below 90000`",
    },
    "⚠️ Invalid format\\. Use `TP,SL` \\(example: `2.0,1.5`\\)": {
        "zh": "⚠️ 格式无效\\. 使用 `TP,SL` \\(例如: `2.0,1.5`\\)",
        "fr": "⚠️ Format invalide\\. Utilisez `TP,SL` \\(exemple : `2.0,1.5`\\)",
        "ar": "⚠️ تنسيق غير صالح\\. استخدم `TP,SL` \\(مثال: `2.0,1.5`\\)",
        "ru": "⚠️ Неверный формат\\. Используйте `TP,SL` \\(пример: `2.0,1.5`\\)",
        "ko": "⚠️ 형식이 잘못되었습니다\\. `TP,SL` 을 사용하세요 \\(예: `2.0,1.5`\\)",
    },
    "Enter notional in USD \\(example: `150`\\)": {
        "zh": "输入名义金额（美元）\\(例如: `150`\\)",
        "fr": "Entrez le montant notionnel en USD \\(exemple : `150`\\)",
        "ar": "أدخل القيمة الاسمية بالدولار \\(مثال: `150`\\)",
        "ru": "Введите номинал в USD \\(пример: `150`\\)",
        "ko": "명목 금액을 USD로 입력하세요 \\(예: `150`\\)",
    },
    "Enter spread in bps \\(example: `6`\\)": {
        "zh": "输入价差（基点）\\(例如: `6`\\)",
        "fr": "Entrez le spread en bps \\(exemple : `6`\\)",
        "ar": "أدخل الفارق بالنقاط الأساسية \\(مثال: `6`\\)",
        "ru": "Введите спред в бп \\(пример: `6`\\)",
        "ko": "스프레드를 bps로 입력하세요 \\(예: `6`\\)",
    },
    "Enter loop interval seconds \\(example: `45`\\)": {
        "zh": "输入循环间隔秒数 \\(例如: `45`\\)",
        "fr": "Entrez l'intervalle de boucle en secondes \\(exemple : `45`\\)",
        "ar": "أدخل فترة التكرار بالثواني \\(مثال: `45`\\)",
        "ru": "Введите интервал цикла в секундах \\(пример: `45`\\)",
        "ko": "루프 간격을 초 단위로 입력하세요 \\(예: `45`\\)",
    },
    "Enter take profit % \\(example: `1\\.2`\\)": {
        "zh": "输入止盈百分比 \\(例如: `1\\.2`\\)",
        "fr": "Entrez le % de prise de bénéfice \\(exemple : `1\\.2`\\)",
        "ar": "أدخل نسبة جني الأرباح \\(مثال: `1\\.2`\\)",
        "ru": "Введите % тейк\\-профита \\(пример: `1\\.2`\\)",
        "ko": "이익 실현 %를 입력하세요 \\(예: `1\\.2`\\)",
    },
    "Enter stop loss % \\(example: `0\\.7`\\)": {
        "zh": "输入止损百分比 \\(例如: `0\\.7`\\)",
        "fr": "Entrez le % de stop loss \\(exemple : `0\\.7`\\)",
        "ar": "أدخل نسبة وقف الخسارة \\(مثال: `0\\.7`\\)",
        "ru": "Введите % стоп\\-лосса \\(пример: `0\\.7`\\)",
        "ko": "손절 %를 입력하세요 \\(예: `0\\.7`\\)",
    },
    "Enter grid levels \\(example: `4`\\)": {
        "zh": "输入网格层数 \\(例如: `4`\\)",
        "fr": "Entrez les niveaux de grille \\(exemple : `4`\\)",
        "ar": "أدخل مستويات الشبكة \\(مثال: `4`\\)",
        "ru": "Введите уровни сетки \\(пример: `4`\\)",
        "ko": "그리드 레벨을 입력하세요 \\(예: `4`\\)",
    },
    "Enter min range % \\(example: `1\\.0`\\)": {
        "zh": "输入最小范围百分比 \\(例如: `1\\.0`\\)",
        "fr": "Entrez le % de plage min \\(exemple : `1\\.0`\\)",
        "ar": "أدخل الحد الأدنى للنطاق % \\(مثال: `1\\.0`\\)",
        "ru": "Введите мин\\. диапазон % \\(пример: `1\\.0`\\)",
        "ko": "최소 범위 %를 입력하세요 \\(예: `1\\.0`\\)",
    },
    "Enter max range % \\(example: `2\\.0`\\)": {
        "zh": "输入最大范围百分比 \\(例如: `2\\.0`\\)",
        "fr": "Entrez le % de plage max \\(exemple : `2\\.0`\\)",
        "ar": "أدخل الحد الأقصى للنطاق % \\(مثال: `2\\.0`\\)",
        "ru": "Введите макс\\. диапазон % \\(пример: `2\\.0`\\)",
        "ko": "최대 범위 %를 입력하세요 \\(예: `2\\.0`\\)",
    },
    "Enter threshold in bps \\(example: `12`\\)": {
        "zh": "输入阈值（基点）\\(例如: `12`\\)",
        "fr": "Entrez le seuil en bps \\(exemple : `12`\\)",
        "ar": "أدخل العتبة بالنقاط الأساسية \\(مثال: `12`\\)",
        "ru": "Введите порог в бп \\(пример: `12`\\)",
        "ko": "임계값을 bps로 입력하세요 \\(예: `12`\\)",
    },
    "Enter close offset in bps \\(example: `25`\\)": {
        "zh": "输入平仓偏移量（基点）\\(例如: `25`\\)",
        "fr": "Entrez le décalage de clôture en bps \\(exemple : `25`\\)",
        "ar": "أدخل إزاحة الإغلاق بالنقاط الأساسية \\(مثال: `25`\\)",
        "ru": "Введите смещение закрытия в бп \\(пример: `25`\\)",
        "ko": "종료 오프셋을 bps로 입력하세요 \\(예: `25`\\)",
    },
    "Enter cycle notional in USD \\(example: `75`\\)": {
        "zh": "输入循环名义金额（美元）\\(例如: `75`\\)",
        "fr": "Entrez le notionnel de cycle en USD \\(exemple : `75`\\)",
        "ar": "أدخل القيمة الاسمية للدورة بالدولار \\(مثال: `75`\\)",
        "ru": "Введите номинал цикла в USD \\(пример: `75`\\)",
        "ko": "사이클 명목 금액을 USD로 입력하세요 \\(예: `75`\\)",
    },
    "Enter optional session cap in USD \\(example: `5000`, or `0` to disable\\)": {
        "zh": "输入可选会话上限（美元）\\(例如: `5000`, 或 `0` 禁用\\)",
        "fr": "Entrez le plafond de session optionnel en USD \\(exemple : `5000`, ou `0` pour désactiver\\)",
        "ar": "أدخل الحد الأقصى الاختياري للجلسة بالدولار \\(مثال: `5000`, أو `0` للتعطيل\\)",
        "ru": "Введите необяз\\. лимит сессии в USD \\(пример: `5000`, или `0` для отключения\\)",
        "ko": "선택적 세션 한도를 USD로 입력하세요 \\(예: `5000`, 또는 `0`으로 비활성화\\)",
    },
    "Enter inventory soft limit in USD \\(example: `45`\\)": {
        "zh": "输入库存软限制（美元）\\(例如: `45`\\)",
        "fr": "Entrez la limite douce d'inventaire en USD \\(exemple : `45`\\)",
        "ar": "أدخل الحد الأقصى المرن للمخزون بالدولار \\(مثال: `45`\\)",
        "ru": "Введите мягкий лимит инвентаря в USD \\(пример: `45`\\)",
        "ko": "인벤토리 소프트 리밋을 USD로 입력하세요 \\(예: `45`\\)",
    },
    "Strategy loop started on {network}.": {
        "zh": "策略循环已在 {network} 上启动。",
        "fr": "Boucle de stratégie démarrée sur {network}.",
        "ar": "بدأت حلقة الاستراتيجية على {network}.",
        "ru": "Цикл стратегии запущен на {network}.",
        "ko": "{network}에서 전략 루프가 시작되었습니다.",
    },
    "⚠️ {strategy} health alert on {product}-PERP ({network}): {streak} consecutive cycle errors.\nLatest: {error}": {
        "zh": "⚠️ {strategy} 健康警报 {product}-PERP ({network}): {streak} 次连续周期错误。\n最新: {error}",
        "fr": "⚠️ Alerte santé {strategy} sur {product}-PERP ({network}) : {streak} erreurs de cycle consécutives.\nDernière : {error}",
        "ar": "⚠️ تنبيه صحة {strategy} على {product}-PERP ({network}): {streak} أخطاء دورة متتالية.\nالأخير: {error}",
        "ru": "⚠️ Предупреждение {strategy} на {product}-PERP ({network}): {streak} последовательных ошибок цикла.\nПоследняя: {error}",
        "ko": "⚠️ {strategy} 상태 알림 {product}-PERP ({network}): {streak}회 연속 사이클 오류.\n최근: {error}",
    },
    "Delta Neutral stopped and auto-closed due to maintenance pause.": {
        "zh": "Delta Neutral 已因维护暂停而停止并自动平仓。",
        "fr": "Delta Neutral arrêté et auto-clôturé en raison d'une pause de maintenance.",
        "ar": "تم إيقاف Delta Neutral وإغلاقه تلقائيًا بسبب توقف الصيانة.",
        "ru": "Delta Neutral остановлен и автоматически закрыт из-за паузы на обслуживание.",
        "ko": "Delta Neutral이 유지보수 중단으로 인해 중지 및 자동 청산되었습니다.",
    },
    "Delta Neutral stop triggered, but auto-close cleanup failed. Please close manually and check open orders. Error: {error}": {
        "zh": "Delta Neutral 停止已触发，但自动平仓清理失败。请手动平仓并检查未成交订单。错误: {error}",
        "fr": "Arrêt Delta Neutral déclenché, mais le nettoyage auto a échoué. Fermez manuellement et vérifiez les ordres ouverts. Erreur : {error}",
        "ar": "تم تشغيل إيقاف Delta Neutral، لكن التنظيف التلقائي فشل. أغلق يدويًا وتحقق من الأوامر المفتوحة. خطأ: {error}",
        "ru": "Остановка Delta Neutral сработала, но автоматическая очистка не удалась. Закройте вручную и проверьте открытые ордера. Ошибка: {error}",
        "ko": "Delta Neutral 중지가 트리거되었지만 자동 청산 정리에 실패했습니다. 수동으로 종료하고 미체결 주문을 확인하세요. 오류: {error}",
    },
    "Stopped {strategy} loop on {network}: active mode changed to {new_mode}.": {
        "zh": "已停止 {strategy} 循环在 {network} 上: 活跃模式已切换为 {new_mode}。",
        "fr": "Boucle {strategy} arrêtée sur {network} : mode actif changé en {new_mode}.",
        "ar": "تم إيقاف حلقة {strategy} على {network}: تم تغيير الوضع النشط إلى {new_mode}.",
        "ru": "Остановлен цикл {strategy} на {network}: активный режим изменен на {new_mode}.",
        "ko": "{network}에서 {strategy} 루프 중지됨: 활성 모드가 {new_mode}로 변경되었습니다.",
    },
    "🛑 {strategy} stopped on {product}-PERP ({network}) - SL hit ({pct}%).": {
        "zh": "🛑 {strategy} 在 {product}-PERP ({network}) 上已停止 - 止损触发 ({pct}%)。",
        "fr": "🛑 {strategy} arrêtée sur {product}-PERP ({network}) - SL atteint ({pct}%).",
        "ar": "🛑 {strategy} توقف على {product}-PERP ({network}) - وقف الخسارة ({pct}%).",
        "ru": "🛑 {strategy} остановлен на {product}-PERP ({network}) - SL сработал ({pct}%).",
        "ko": "🛑 {strategy}이(가) {product}-PERP ({network})에서 중지됨 - SL 도달 ({pct}%).",
    },
    "⚠️ SL triggered for {strategy} on {product}-PERP ({network}), but full cleanup failed. Please close remaining exposure on Nado. Error: {error}": {
        "zh": "⚠️ {strategy} 在 {product}-PERP ({network}) 上止损已触发，但完全清理失败。请在 Nado 上手动关闭剩余仓位。错误: {error}",
        "fr": "⚠️ SL déclenché pour {strategy} sur {product}-PERP ({network}), mais le nettoyage complet a échoué. Fermez manuellement sur Nado. Erreur : {error}",
        "ar": "⚠️ تم تشغيل وقف الخسارة لـ {strategy} على {product}-PERP ({network})، لكن التنظيف الكامل فشل. أغلق التعرض المتبقي على Nado. خطأ: {error}",
        "ru": "⚠️ SL сработал для {strategy} на {product}-PERP ({network}), но полная очистка не удалась. Закройте оставшуюся экспозицию на Nado. Ошибка: {error}",
        "ko": "⚠️ {strategy}의 {product}-PERP ({network})에서 SL이 트리거되었지만 전체 정리에 실패했습니다. Nado에서 남은 포지션을 수동으로 종료하세요. 오류: {error}",
    },
    "✅ {strategy} target reached on {product}-PERP ({network}) - TP hit ({pct}%).": {
        "zh": "✅ {strategy} 在 {product}-PERP ({network}) 上达到目标 - 止盈触发 ({pct}%)。",
        "fr": "✅ {strategy} objectif atteint sur {product}-PERP ({network}) - TP atteint ({pct}%).",
        "ar": "✅ {strategy} وصل للهدف على {product}-PERP ({network}) - جني الأرباح ({pct}%).",
        "ru": "✅ {strategy} цель достигнута на {product}-PERP ({network}) - TP сработал ({pct}%).",
        "ko": "✅ {strategy}이(가) {product}-PERP ({network})에서 목표 도달 - TP 도달 ({pct}%).",
    },
    "⚠️ TP triggered for {strategy} on {product}-PERP ({network}), but full cleanup failed. Please close remaining exposure on Nado. Error: {error}": {
        "zh": "⚠️ {strategy} 在 {product}-PERP ({network}) 上止盈已触发，但完全清理失败。请在 Nado 上手动关闭剩余仓位。错误: {error}",
        "fr": "⚠️ TP déclenché pour {strategy} sur {product}-PERP ({network}), mais le nettoyage complet a échoué. Fermez manuellement sur Nado. Erreur : {error}",
        "ar": "⚠️ تم تشغيل جني الأرباح لـ {strategy} على {product}-PERP ({network})، لكن التنظيف الكامل فشل. أغلق التعرض المتبقي على Nado. خطأ: {error}",
        "ru": "⚠️ TP сработал для {strategy} на {product}-PERP ({network}), но полная очистка не удалась. Закройте оставшуюся экспозицию на Nado. Ошибка: {error}",
        "ko": "⚠️ {strategy}의 {product}-PERP ({network})에서 TP가 트리거되었지만 전체 정리에 실패했습니다. Nado에서 남은 포지션을 수동으로 종료하세요. 오류: {error}",
    },
    "✅ {strategy} completed on {product}-PERP ({network}).": {
        "zh": "✅ {strategy} 在 {product}-PERP ({network}) 上已完成。",
        "fr": "✅ {strategy} terminée sur {product}-PERP ({network}).",
        "ar": "✅ {strategy} اكتمل على {product}-PERP ({network}).",
        "ru": "✅ {strategy} завершен на {product}-PERP ({network}).",
        "ko": "✅ {strategy}이(가) {product}-PERP ({network})에서 완료되었습니다.",
    },
    "Could not verify": {"zh": "无法验证", "fr": "Impossible de vérifier", "ar": "تعذّر التحقق", "ru": "Не удалось проверить", "ko": "확인 불가"},
    "Exchange has": {"zh": "交易所显示", "fr": "L'échange a", "ar": "المنصة لديها", "ru": "Биржа имеет", "ko": "거래소 보유"},
    "→ Disable 1-Click Trading on Nado, then re-link using Advanced 1CT with the bot's key.": {
        "zh": "→ 在 Nado 上禁用一键交易，然后使用高级 1CT 重新关联机器人密钥。",
        "fr": "→ Désactivez le trading en un clic sur Nado, puis reliez avec la clé du bot via 1CT avancé.",
        "ar": "→ قم بتعطيل التداول بنقرة واحدة على Nado، ثم أعد الربط باستخدام 1CT المتقدم بمفتاح البوت.",
        "ru": "→ Отключите 1-Click Trading на Nado, затем повторно привяжите через Advanced 1CT с ключом бота.",
        "ko": "→ Nado에서 1클릭 거래를 비활성화한 후, Advanced 1CT로 봇 키를 다시 연결하세요.",
    },
    "→ Go to Nado Settings → 1-Click Trading → Advanced 1CT → paste bot's key → enable and save.": {
        "zh": "→ 进入 Nado 设置 → 一键交易 → 高级 1CT → 粘贴机器人密钥 → 启用并保存。",
        "fr": "→ Allez dans Paramètres Nado → Trading 1 clic → 1CT avancé → collez la clé du bot → activez et enregistrez.",
        "ar": "→ اذهب إلى إعدادات Nado → التداول بنقرة واحدة → 1CT المتقدم → الصق مفتاح البوت → فعّل واحفظ.",
        "ru": "→ Перейдите в Настройки Nado → 1-Click Trading → Advanced 1CT → вставьте ключ бота → включите и сохраните.",
        "ko": "→ Nado 설정 → 1클릭 거래 → Advanced 1CT → 봇 키 붙여넣기 → 활성화 후 저장.",
    },
    "LINKED (not verified)": {"zh": "已关联（未验证）", "fr": "LIÉ (non vérifié)", "ar": "مرتبط (غير محقق)", "ru": "ПРИВЯЗАН (не проверен)", "ko": "연결됨 (미확인)"},
    "Use the 👛 Wallet button to link or revoke your 1CT key\\.": {
        "zh": "使用 👛 钱包按钮关联或撤销您的 1CT 密钥。",
        "fr": "Utilisez le bouton 👛 Portefeuille pour lier ou révoquer votre clé 1CT\\.",
        "ar": "استخدم زر 👛 المحفظة لربط أو إلغاء مفتاح 1CT الخاص بك\\.",
        "ru": "Используйте кнопку 👛 Кошелёк для привязки или отзыва ключа 1CT\\.",
        "ko": "👛 지갑 버튼을 사용해 1CT 키를 연결하거나 해제하세요\\.",
    },
    "Slippage": {"zh": "滑点", "fr": "Glissement", "ar": "الانزلاق السعري", "ru": "Проскальзывание", "ko": "슬리피지"},
    "Refresh": {"zh": "刷新", "fr": "Actualisation", "ar": "تحديث", "ru": "Обновление", "ko": "갱신"},
    "Notional": {"zh": "名义价值", "fr": "Notionnel", "ar": "القيمة الاسمية", "ru": "Номинал", "ko": "명목 가치"},
    "Spread": {"zh": "价差", "fr": "Écart", "ar": "الفارق", "ru": "Спред", "ko": "스프레드"},
    "Interval": {"zh": "间隔", "fr": "Intervalle", "ar": "الفاصل الزمني", "ru": "Интервал", "ko": "간격"},
    "Bid": {"zh": "买价", "fr": "Achat", "ar": "سعر الشراء", "ru": "Покупка", "ko": "매수"},
    "Ask": {"zh": "卖价", "fr": "Vente", "ar": "سعر البيع", "ru": "Продажа", "ko": "매도"},
    "PnL": {"zh": "盈亏", "fr": "PnL", "ar": "ر/خ", "ru": "П/У", "ko": "손익"},
    "Side": {"zh": "方向", "fr": "Côté", "ar": "الجانب", "ru": "Сторона", "ko": "방향"},
    "Order": {"zh": "订单", "fr": "Ordre", "ar": "أمر", "ru": "Ордер", "ko": "주문"},
    "Product": {"zh": "产品", "fr": "Produit", "ar": "المنتج", "ru": "Продукт", "ko": "상품"},
    "Size": {"zh": "数量", "fr": "Taille", "ar": "الحجم", "ru": "Размер", "ko": "크기"},
    "Limit": {"zh": "限价", "fr": "Limite", "ar": "السعر المحدد", "ru": "Лимит", "ko": "지정가"},
    "TP": {"zh": "止盈", "fr": "TP", "ar": "TP", "ru": "ТП", "ko": "익절"},
    "SL": {"zh": "止损", "fr": "SL", "ar": "SL", "ru": "СЛ", "ko": "손절"},
    "Leverage": {"zh": "杠杆", "fr": "Levier", "ar": "الرافعة", "ru": "Плечо", "ko": "레버리지"},
    "Example: `above 100000`": {
        "zh": "示例：`above 100000`",
        "fr": "Exemple : `above 100000`",
        "ar": "مثال: `above 100000`",
        "ru": "Пример: `above 100000`",
        "ko": "예시: `above 100000`",
    },
    "Example: `below 90000`": {
        "zh": "示例：`below 90000`",
        "fr": "Exemple : `below 90000`",
        "ar": "مثال: `below 90000`",
        "ru": "Пример: `below 90000`",
        "ko": "예시: `below 90000`",
    },
    "⚠️ {msg}": {
        "zh": "⚠️ {msg}",
        "fr": "⚠️ {msg}",
        "ar": "⚠️ {msg}",
        "ru": "⚠️ {msg}",
        "ko": "⚠️ {msg}",
    },
    "✅ Default leverage set to {lev}x\n\n{settings}": {
        "zh": "✅ 默认杠杆已设置为 {lev}x\n\n{settings}",
        "fr": "✅ Levier par défaut réglé à {lev}x\n\n{settings}",
        "ar": "✅ تم تعيين الرافعة الافتراضية إلى {lev}x\n\n{settings}",
        "ru": "✅ Плечо по умолчанию установлено на {lev}x\n\n{settings}",
        "ko": "✅ 기본 레버리지가 {lev}x로 설정되었습니다\n\n{settings}",
    },
    "✅ Slippage set to {slip}%\n\n{settings}": {
        "zh": "✅ 滑点已设置为 {slip}%\n\n{settings}",
        "fr": "✅ Glissement défini à {slip}%\n\n{settings}",
        "ar": "✅ تم تعيين الانزلاق إلى {slip}%\n\n{settings}",
        "ru": "✅ Проскальзывание установлено на {slip}%\n\n{settings}",
        "ko": "✅ 슬리피지가 {slip}%로 설정되었습니다\n\n{settings}",
    },
    "✅ Risk profile set to *{profile}*\n\n{settings}": {
        "zh": "✅ 风险档案已设置为 *{profile}*\n\n{settings}",
        "fr": "✅ Profil de risque réglé sur *{profile}*\n\n{settings}",
        "ar": "✅ تم تعيين ملف تعريف المخاطر إلى *{profile}*\n\n{settings}",
        "ru": "✅ Профиль риска установлен на *{profile}*\n\n{settings}",
        "ko": "✅ 위험 프로필이 *{profile}*으로 설정되었습니다\n\n{settings}",
    },
    "🔔 *Alert for {product}\\-PERP*\n\n{enter_condition}\n{ex_above}\n{ex_below}": {
        "zh": "🔔 *{product}\\-PERP 提醒*\n\n{enter_condition}\n{ex_above}\n{ex_below}",
        "fr": "🔔 *Alerte pour {product}\\-PERP*\n\n{enter_condition}\n{ex_above}\n{ex_below}",
        "ar": "🔔 *تنبيه لـ {product}\\-PERP*\n\n{enter_condition}\n{ex_above}\n{ex_below}",
        "ru": "🔔 *Уведомление для {product}\\-PERP*\n\n{enter_condition}\n{ex_above}\n{ex_below}",
        "ko": "🔔 *{product}\\-PERP 알림*\n\n{enter_condition}\n{ex_above}\n{ex_below}",
    },
    "{prefix} {msg}": {
        "zh": "{prefix} {msg}",
        "fr": "{prefix} {msg}",
        "ar": "{prefix} {msg}",
        "ru": "{prefix} {msg}",
        "ko": "{prefix} {msg}",
    },
    "{switch_msg}\n\n{wallet_info}": {
        "zh": "{switch_msg}\n\n{wallet_info}",
        "fr": "{switch_msg}\n\n{wallet_info}",
        "ar": "{switch_msg}\n\n{wallet_info}",
        "ru": "{switch_msg}\n\n{wallet_info}",
        "ko": "{switch_msg}\n\n{wallet_info}",
    },
    "🧠 *Ask NadoBro AI Console*\n\nAsk me anything about Nado \\(docs, dev docs, API, website, X updates, troubleshooting\\)\\!\n\nExamples:\n  • `What is unified margin?`\n  • `How do liquidations work?`\n  • `What order types are available?`\n  • `How do I deposit funds?`\n  • `What changed recently on Nado X?`\n  • `How do I sign gateway API requests?`\n  • `What is the NLP vault?`\n  • `What are the trading fees?`\n\nType your question below:": {
        "zh": "🧠 *NadoBro AI 控制台*\n\n关于 Nado 的任何问题都可以问我\\(文档、开发文档、API、网站、X 动态、故障排除\\)\\!\n\n示例:\n  • `什么是统一保证金？`\n  • `清算如何运作？`\n  • `有哪些订单类型？`\n  • `如何充值？`\n  • `Nado X 最近有什么变化？`\n  • `如何签署网关API请求？`\n  • `什么是NLP金库？`\n  • `交易手续费是多少？`\n\n在下方输入您的问题：",
        "fr": "🧠 *Console IA NadoBro*\n\nPosez\\-moi n'importe quelle question sur Nado \\(docs, API, site web, X, dépannage\\)\\!\n\nExemples :\n  • `Qu'est-ce que la marge unifiée ?`\n  • `Comment fonctionnent les liquidations ?`\n  • `Quels types d'ordres sont disponibles ?`\n  • `Comment déposer des fonds ?`\n  • `Quoi de neuf sur Nado X ?`\n  • `Comment signer les requêtes API ?`\n  • `Qu'est-ce que le vault NLP ?`\n  • `Quels sont les frais de trading ?`\n\nTapez votre question ci\\-dessous :",
        "ar": "🧠 *وحدة تحكم NadoBro AI*\n\nاسألني أي شيء عن Nado \\(المستندات، API، الموقع، X، استكشاف الأخطاء\\)\\!\n\nأمثلة:\n  • `ما هو الهامش الموحد؟`\n  • `كيف تعمل التصفية؟`\n  • `ما أنواع الأوامر المتاحة؟`\n  • `كيف أودع الأموال؟`\n  • `ما الجديد في Nado X؟`\n  • `كيف أوقع طلبات API؟`\n  • `ما هو خزنة NLP؟`\n  • `ما هي رسوم التداول؟`\n\nاكتب سؤالك أدناه:",
        "ru": "🧠 *Консоль NadoBro AI*\n\nСпрашивайте о Nado что угодно \\(документация, API, сайт, X, устранение неполадок\\)\\!\n\nПримеры:\n  • `Что такое единая маржа?`\n  • `Как работают ликвидации?`\n  • `Какие типы ордеров доступны?`\n  • `Как пополнить баланс?`\n  • `Что нового в Nado X?`\n  • `Как подписывать запросы API?`\n  • `Что такое NLP хранилище?`\n  • `Какие комиссии за торговлю?`\n\nВведите свой вопрос ниже:",
        "ko": "🧠 *NadoBro AI 콘솔*\n\nNado에 대해 무엇이든 질문하세요\\(문서, API, 웹사이트, X, 문제 해결\\)\\!\n\n예시:\n  • `통합 마진이란?`\n  • `청산은 어떻게 작동하나요?`\n  • `어떤 주문 유형이 있나요?`\n  • `자금을 어떻게 입금하나요?`\n  • `Nado X에 최근 변경 사항은?`\n  • `게이트웨이 API 요청에 어떻게 서명하나요?`\n  • `NLP 금고란 무엇인가요?`\n  • `거래 수수료는 얼마인가요?`\n\n아래에 질문을 입력하세요:",
    },
    "Action": {
        "zh": "操作",
        "fr": "Action",
        "ar": "الإجراء",
        "ru": "Действие",
        "ko": "동작",
    },
    "Address": {
        "zh": "地址",
        "fr": "Adresse",
        "ar": "العنوان",
        "ru": "Адрес",
        "ko": "주소",
    },
    "Blocked": {
        "zh": "已阻止",
        "fr": "Bloqué",
        "ar": "محظور",
        "ru": "Заблокировано",
        "ko": "차단됨",
    },
    "Could not fetch prices\\.": {
        "zh": "无法获取价格数据。",
        "fr": "Impossible de récupérer les prix\\.",
        "ar": "تعذر جلب الأسعار\\.",
        "ru": "Не удалось получить цены\\.",
        "ko": "가격 데이터를 가져올 수 없습니다\\.",
    },
    "Deposit ≥ \\$5 USDT0 to:": {
        "zh": "存入 ≥ $5 USDT0 至：",
        "fr": "Déposez ≥ 5 $ USDT0 à :",
        "ar": "أودع ≥ 5$ USDT0 إلى:",
        "ru": "Внесите ≥ $5 USDT0 на:",
        "ko": "≥ $5 USDT0 입금 주소:",
    },
    "Failed to arm SL rule.": {
        "zh": "止损规则设置失败。",
        "fr": "Échec de l'activation de la règle SL.",
        "ar": "فشل في تفعيل قاعدة وقف الخسارة.",
        "ru": "Не удалось активировать правило SL.",
        "ko": "SL 규칙 설정 실패.",
    },
    "Failed to place TP order.": {
        "zh": "止盈订单下单失败。",
        "fr": "Échec de l'ordre TP.",
        "ar": "فشل في وضع أمر جني الأرباح.",
        "ru": "Не удалось разместить ордер TP.",
        "ko": "TP 주문 실패.",
    },
    "Holding": {
        "zh": "持仓中",
        "fr": "En attente",
        "ar": "احتفاظ",
        "ru": "Удержание",
        "ko": "보유 중",
    },
    "N/A": {
        "zh": "不适用",
        "fr": "N/D",
        "ar": "غ/م",
        "ru": "Н/Д",
        "ko": "해당없음",
    },
    "PAUSED": {
        "zh": "已暂停",
        "fr": "EN PAUSE",
        "ar": "متوقف مؤقتاً",
        "ru": "ПРИОСТАНОВЛЕНО",
        "ko": "일시정지",
    },
    "Price": {
        "zh": "价格",
        "fr": "Prix",
        "ar": "السعر",
        "ru": "Цена",
        "ko": "가격",
    },
    "Stop Loss": {
        "zh": "止损",
        "fr": "Stop Loss",
        "ar": "وقف الخسارة",
        "ru": "Стоп-лосс",
        "ko": "스탑로스",
    },
    "Take Profit": {
        "zh": "止盈",
        "fr": "Take Profit",
        "ar": "جني الأرباح",
        "ru": "Тейк-профит",
        "ko": "테이크프로핏",
    },
    "Total": {
        "zh": "总计",
        "fr": "Total",
        "ar": "الإجمالي",
        "ru": "Всего",
        "ko": "합계",
    },
    "ℹ️ Your {side} {size} {product} position on {network} was not opened by {strategy}, so it was left open. All resting orders on this market were cancelled, including your own take-profit or stop orders: place them again if you need them.": {
        "zh": "ℹ️ 您在 {network} 上的 {side} {size} {product} 仓位不是由 {strategy} 开立的，因此已保留。该市场的所有挂单均已取消，包括您自己的止盈或止损单：如有需要请重新下单。",
        "fr": "ℹ️ Votre position {side} {size} {product} sur {network} n'a pas été ouverte par {strategy} et a donc été laissée ouverte. Tous les ordres en attente sur ce marché ont été annulés, y compris vos propres ordres take-profit ou stop : replacez-les si nécessaire.",
        "ar": "ℹ️ مركزك {side} {size} {product} على {network} لم يفتحه {strategy}، لذلك تُرك مفتوحًا. أُلغيت جميع الأوامر المعلقة في هذا السوق، بما فيها أوامر جني الأرباح أو وقف الخسارة الخاصة بك: ضعها من جديد إذا كنت تحتاجها.",
        "ru": "ℹ️ Ваша позиция {side} {size} {product} в сети {network} была открыта не {strategy}, поэтому она оставлена открытой. Все отложенные ордера на этом рынке отменены, включая ваши тейк-профит и стоп-ордера: выставьте их снова, если они нужны.",
        "ko": "ℹ️ {network}의 {side} {size} {product} 포지션은 {strategy}가 연 것이 아니므로 그대로 두었습니다. 이 마켓의 모든 미체결 주문은 직접 설정한 익절/손절 주문을 포함해 취소되었습니다. 필요하면 다시 설정하세요.",
    },
    "⚠️ A {side} {size} {product} position on {network} is still open. It could not be confirmed that {strategy} opened it, so it was not closed. All resting orders on this market were cancelled. Check it in Portfolio and close it there if you do not want it.": {
        "zh": "⚠️ {network} 上仍有一个 {side} {size} {product} 仓位未平。无法确认它是由 {strategy} 开立的，因此没有平仓。该市场的所有挂单均已取消。请在投资组合中查看，如不需要可在那里平仓。",
        "fr": "⚠️ Une position {side} {size} {product} sur {network} est toujours ouverte. Il n'a pas été possible de confirmer que {strategy} l'a ouverte ; elle n'a donc pas été fermée. Tous les ordres en attente sur ce marché ont été annulés. Vérifiez-la dans Portefeuille et fermez-la si vous n'en voulez pas.",
        "ar": "⚠️ لا يزال مركز {side} {size} {product} على {network} مفتوحًا. تعذّر التأكد من أن {strategy} هو من فتحه، لذلك لم يُغلق. أُلغيت جميع الأوامر المعلقة في هذا السوق. راجعه في المحفظة وأغلقه من هناك إذا كنت لا تريده.",
        "ru": "⚠️ Позиция {side} {size} {product} в сети {network} всё ещё открыта. Не удалось подтвердить, что её открыла стратегия {strategy}, поэтому она не закрыта. Все отложенные ордера на этом рынке отменены. Проверьте её в портфеле и закройте там, если она вам не нужна.",
        "ko": "⚠️ {network}에 {side} {size} {product} 포지션이 아직 열려 있습니다. {strategy}가 연 포지션인지 확인할 수 없어 청산하지 않았습니다. 이 마켓의 모든 미체결 주문은 취소되었습니다. 포트폴리오에서 확인하고 필요 없으면 직접 청산하세요.",
    },
    "ℹ️ {count} resting {product} order(s) on {network} were not placed by {strategy}, so they were left in place. Check Orders if you want to cancel them.": {
        "zh": "ℹ️ {network} 上有 {count} 个 {product} 挂单不是由 {strategy} 下的，因此已保留。如需取消，请查看订单。",
        "fr": "ℹ️ {count} ordre(s) {product} en attente sur {network} n'ont pas été placés par {strategy} et ont donc été laissés en place. Consultez Ordres si vous souhaitez les annuler.",
        "ar": "ℹ️ {count} من أوامر {product} المعلقة على {network} لم يضعها {strategy}، لذلك تُركت كما هي. راجع الأوامر إذا أردت إلغاءها.",
        "ru": "ℹ️ Ордеров {product} в сети {network}, размещённых не {strategy}: {count}. Они оставлены на месте. Проверьте раздел ордеров, если хотите их отменить.",
        "ko": "ℹ️ {network}의 {product} 미체결 주문 {count}건은 {strategy}가 넣은 주문이 아니므로 그대로 두었습니다. 취소하려면 주문을 확인하세요.",
    },
    "ℹ️ Your old stop-loss on {product} at ${price} ({network}) was removed: the position it was set for is no longer open. Nothing was traded. If you hold a newer position there, set a new stop for it.": {
        "zh": "ℹ️ 您在 {product} 上的旧止损 ${price}（{network}）已移除：设置该止损时的仓位已不存在。未进行任何交易。如果您在该市场持有新的仓位，请为其设置新的止损。",
        "fr": "ℹ️ Votre ancien stop-loss sur {product} à ${price} ({network}) a été supprimé : la position pour laquelle il avait été défini n'est plus ouverte. Aucun ordre n'a été passé. Si vous y détenez une position plus récente, définissez un nouveau stop.",
        "ar": "ℹ️ تمت إزالة وقف الخسارة القديم على {product} عند ${price} ({network}): المركز الذي ضُبط من أجله لم يعد مفتوحًا. لم يتم تنفيذ أي صفقة. إذا كان لديك مركز أحدث هناك، فاضبط له وقفًا جديدًا.",
        "ru": "ℹ️ Ваш старый стоп-лосс по {product} на ${price} ({network}) удалён: позиция, для которой он был установлен, больше не открыта. Сделок не было. Если у вас там более новая позиция, задайте для неё новый стоп.",
        "ko": "ℹ️ {product} ${price} ({network})의 기존 손절이 제거되었습니다. 해당 손절을 설정한 포지션이 더 이상 열려 있지 않습니다. 거래는 없었습니다. 그 시장에 새 포지션이 있다면 손절을 새로 설정하세요.",
    },
    "ℹ️ Your stop-loss on {product} at ${price} ({network}) was removed: it was set for a wallet that is no longer linked. Nothing was traded. Check that wallet's position on Nado.": {
        "zh": "ℹ️ 您在 {product} 上的止损 ${price}（{network}）已移除：它属于一个已不再关联的钱包。未进行任何交易。请在 Nado 上检查该钱包的仓位。",
        "fr": "ℹ️ Votre stop-loss sur {product} à ${price} ({network}) a été supprimé : il avait été défini pour un portefeuille qui n'est plus lié. Aucun ordre n'a été passé. Vérifiez la position de ce portefeuille sur Nado.",
        "ar": "ℹ️ تمت إزالة وقف الخسارة على {product} عند ${price} ({network}): فقد ضُبط لمحفظة لم تعد مرتبطة. لم يتم تنفيذ أي صفقة. تحقق من مركز تلك المحفظة على Nado.",
        "ru": "ℹ️ Ваш стоп-лосс по {product} на ${price} ({network}) удалён: он был установлен для кошелька, который больше не привязан. Сделок не было. Проверьте позицию этого кошелька на Nado.",
        "ko": "ℹ️ {product} ${price} ({network})의 손절이 제거되었습니다. 더 이상 연결되지 않은 지갑에 설정된 손절입니다. 거래는 없었습니다. Nado에서 해당 지갑의 포지션을 확인하세요.",
    },
    "The exchange's minimum order size is larger than this stop, so {closed} {product} was closed instead of {size}.": {
        "zh": "交易所的最小下单量大于该止损的数量，因此平仓了 {closed} {product}，而不是 {size}。",
        "fr": "La taille minimale d'ordre de la plateforme dépasse celle de ce stop : {closed} {product} ont été clôturés au lieu de {size}.",
        "ar": "الحد الأدنى لحجم الأمر في المنصة أكبر من حجم هذا الوقف، لذلك أُغلق {closed} من {product} بدلًا من {size}.",
        "ru": "Минимальный размер ордера на бирже больше этого стопа, поэтому закрыто {closed} {product} вместо {size}.",
        "ko": "거래소의 최소 주문 수량이 이 손절 수량보다 커서 {size} 대신 {product} {closed}를 청산했습니다.",
    },
    "The stop covered {closed} {product}. {left} is still open and this stop does not protect it.": {
        "zh": "该止损覆盖了 {closed} {product}。仍有 {left} 未平仓，且不受此止损保护。",
        "fr": "Le stop couvrait {closed} {product}. {left} reste ouvert et n'est pas protégé par ce stop.",
        "ar": "غطّى الوقف {closed} من {product}. ما زال {left} مفتوحًا ولا يحميه هذا الوقف.",
        "ru": "Стоп покрывал {closed} {product}. Ещё открыто {left}, этот стоп их не защищает.",
        "ko": "이 손절은 {product} {closed}에 적용되었습니다. {left}는 아직 열려 있으며 이 손절로 보호되지 않습니다.",
    },
    "⚠️ Your stop-loss on {product} at ${price} ({network}) was reached. Closed: {closed}. Not closed yet: {left}. The stop stays armed and closes the rest as soon as it can.": {
        "zh": "⚠️ 您在 {product} 上的止损 ${price}（{network}）已触发。已平仓：{closed}。尚未平仓：{left}。该止损保持有效，并会尽快平掉剩余部分。",
        "fr": "⚠️ Votre stop-loss sur {product} à ${price} ({network}) a été atteint. Clôturé : {closed}. Pas encore clôturé : {left}. Le stop reste actif et clôturera le reste dès que possible.",
        "ar": "⚠️ تم بلوغ وقف الخسارة على {product} عند ${price} ({network}). أُغلق: {closed}. لم يُغلق بعد: {left}. يبقى الوقف مفعّلًا وسيغلق الباقي في أقرب وقت ممكن.",
        "ru": "⚠️ Ваш стоп-лосс по {product} на ${price} ({network}) достигнут. Закрыто: {closed}. Ещё не закрыто: {left}. Стоп остаётся активным и закроет остаток, как только сможет.",
        "ko": "⚠️ {product} ${price} ({network}) 손절가에 도달했습니다. 청산됨: {closed}. 아직 청산되지 않음: {left}. 손절은 계속 유효하며 가능해지는 즉시 나머지를 청산합니다.",
    },
    "A strategy is trading this market, and none of the open position is known to be yours, so there is nothing of yours to protect. The strategy has its own stop-loss and take-profit.": {
        "zh": "有策略正在该市场交易，且未发现当前仓位中有属于您的部分，因此没有需要保护的仓位。该策略有自己的止损和止盈。",
        "fr": "Une stratégie trade ce marché et aucune part de la position ouverte n’est identifiée comme la vôtre : il n’y a donc rien à protéger. La stratégie a son propre stop-loss et son propre take-profit.",
        "ar": "هناك استراتيجية تتداول في هذا السوق، ولا يوجد جزء معروف من المركز المفتوح يخصك، لذلك لا يوجد ما يمكن حمايته. للاستراتيجية وقف خسارة وجني أرباح خاصان بها.",
        "ru": "На этом рынке торгует стратегия, и ни одна часть открытой позиции не определена как ваша, поэтому защищать нечего. У стратегии есть собственные стоп-лосс и тейк-профит.",
        "ko": "이 마켓에서 전략이 거래 중이며, 열린 포지션 중 회원님의 것으로 확인된 부분이 없어 보호할 대상이 없습니다. 전략에는 자체 손절과 익절이 있습니다.",
    },
    "A strategy on this market holds the opposite side, and the exchange counts the two as one position.": {
        "zh": "该市场上的一个策略持有相反方向的仓位，而交易所将两者合并计算为一个仓位。",
        "fr": "Une stratégie sur ce marché détient le sens opposé, et la plateforme compte les deux comme une seule position.",
        "ar": "تحتفظ استراتيجية في هذا السوق بالاتجاه المعاكس، والمنصة تحتسب الاثنين كمركز واحد.",
        "ru": "Стратегия на этом рынке держит противоположную сторону, а биржа считает обе позиции одной.",
        "ko": "이 시장의 전략이 반대 방향을 보유하고 있으며, 거래소는 둘을 하나의 포지션으로 계산합니다.",
    },
    "A strategy trades this market too, and it is not certain which part of the open position is yours. Close your part by hand, or stop the strategy.": {
        "zh": "有一个策略也在交易该市场，目前无法确定未平仓位中哪一部分是您的。请手动平掉您的部分，或停止该策略。",
        "fr": "Une stratégie trade aussi ce marché, et il n'est pas certain quelle part de la position ouverte est la vôtre. Clôturez votre part à la main ou arrêtez la stratégie.",
        "ar": "تتداول استراتيجية في هذا السوق أيضًا، وليس من المؤكد أي جزء من المركز المفتوح يخصك. أغلق الجزء الخاص بك يدويًا، أو أوقف الاستراتيجية.",
        "ru": "На этом рынке торгует и стратегия, и нельзя точно сказать, какая часть открытой позиции ваша. Закройте свою часть вручную или остановите стратегию.",
        "ko": "이 시장에서 전략도 거래 중이며, 열린 포지션 중 어느 부분이 귀하의 것인지 확실하지 않습니다. 본인 몫을 직접 청산하거나 전략을 중지하세요.",
    },
    "This stop is below the exchange's minimum order, and a larger order would close part of your strategy's position. Stop the strategy, and the stop can close your part.": {
        "zh": "该止损低于交易所的最小下单量，而更大的订单会平掉您策略的部分仓位。停止该策略后，此止损即可平掉您的部分。",
        "fr": "Ce stop est inférieur à l'ordre minimal de la plateforme, et un ordre plus grand clôturerait une partie de la position de votre stratégie. Arrêtez la stratégie, et le stop pourra clôturer votre part.",
        "ar": "هذا الوقف أقل من الحد الأدنى للأمر في المنصة، وأي أمر أكبر سيغلق جزءًا من مركز استراتيجيتك. أوقف الاستراتيجية ليتمكن الوقف من إغلاق الجزء الخاص بك.",
        "ru": "Этот стоп меньше минимального ордера биржи, а более крупный ордер закрыл бы часть позиции вашей стратегии. Остановите стратегию, и стоп сможет закрыть вашу часть.",
        "ko": "이 손절은 거래소의 최소 주문보다 작고, 더 큰 주문은 전략 포지션의 일부를 청산하게 됩니다. 전략을 중지하면 손절이 귀하의 몫을 청산할 수 있습니다.",
    },
    "Your earlier take profit could not be confirmed cancelled. Check Orders and cancel it there.": {
        "zh": "无法确认您之前的止盈单已取消。请查看订单并在那里取消。",
        "fr": "L'annulation de votre ancien take profit n'a pas pu être confirmée. Consultez Ordres et annulez-le là.",
        "ar": "تعذر تأكيد إلغاء أمر جني الأرباح السابق. راجع الأوامر وألغِه من هناك.",
        "ru": "Не удалось подтвердить отмену прежнего тейк-профита. Проверьте раздел ордеров и отмените его там.",
        "ko": "이전 테이크프로핏의 취소를 확인할 수 없습니다. 주문에서 확인하고 직접 취소하세요.",
    },
    "Your earlier stop-loss could not be removed and may still fire. Please set the stop again.": {
        "zh": "无法移除您之前的止损，它仍可能触发。请重新设置止损。",
        "fr": "Votre ancien stop-loss n'a pas pu être supprimé et peut encore se déclencher. Veuillez redéfinir le stop.",
        "ar": "تعذرت إزالة وقف الخسارة السابق وقد يُفعَّل. يرجى ضبط الوقف مرة أخرى.",
        "ru": "Не удалось удалить прежний стоп-лосс, он ещё может сработать. Задайте стоп ещё раз.",
        "ko": "이전 손절을 제거하지 못해 여전히 실행될 수 있습니다. 손절을 다시 설정하세요.",
    },
    "Order not confirmed": {
        "zh": "订单未确认",
        "fr": "Ordre non confirmé",
        "ar": "لم يتم تأكيد الأمر",
        "ru": "Ордер не подтверждён",
        "ko": "주문 미확인",
    },
    "The exchange did not confirm this order, so it may have gone through. Check your open orders and positions before trying again.": {
        "zh": "交易所未确认此订单，它可能已经成交。请先检查您的挂单和仓位，再重试。",
        "fr": "L'exchange n'a pas confirmé cet ordre, il a peut-être été exécuté. Vérifiez vos ordres ouverts et vos positions avant de réessayer.",
        "ar": "لم تؤكد المنصة هذا الأمر، وقد يكون نُفّذ. تحقق من أوامرك المفتوحة ومراكزك قبل المحاولة مرة أخرى.",
        "ru": "Биржа не подтвердила этот ордер, возможно, он исполнен. Проверьте открытые ордера и позиции, прежде чем повторять.",
        "ko": "거래소가 이 주문을 확인하지 않았으므로 체결되었을 수 있습니다. 다시 시도하기 전에 미체결 주문과 포지션을 확인하세요.",
    },
    "Your take profit and stop loss were not set.": {
        "zh": "您的止盈和止损未设置。",
        "fr": "Votre take profit et votre stop loss n'ont pas été définis.",
        "ar": "لم يتم ضبط جني الأرباح ووقف الخسارة.",
        "ru": "Ваши тейк-профит и стоп-лосс не установлены.",
        "ko": "테이크프로핏과 스탑로스가 설정되지 않았습니다.",
    },
    "Take profit and stop loss can't be attached to a limit order. Nothing was placed. Place the limit order without them, then set TP/SL once it has filled.": {
        "zh": "限价单无法附带止盈和止损。未下任何订单。请先下不带止盈止损的限价单，成交后再设置 TP/SL。",
        "fr": "Un take profit et un stop loss ne peuvent pas être attachés à un ordre limite. Rien n'a été placé. Placez l'ordre limite sans eux, puis définissez TP/SL une fois l'ordre exécuté.",
        "ar": "لا يمكن إرفاق جني الأرباح ووقف الخسارة بأمر محدد السعر. لم يتم وضع أي أمر. ضع الأمر بدونهما، ثم اضبط TP/SL بعد تنفيذه.",
        "ru": "К лимитному ордеру нельзя прикрепить тейк-профит и стоп-лосс. Ничего не размещено. Разместите лимитный ордер без них, а после исполнения задайте TP/SL.",
        "ko": "지정가 주문에는 테이크프로핏과 스탑로스를 붙일 수 없습니다. 아무 주문도 제출되지 않았습니다. 먼저 지정가 주문만 넣고, 체결된 뒤 TP/SL을 설정하세요.",
    },
    "Could not read your balance from the exchange right now. Nothing was placed. Please try again in a moment.": {
        "zh": "目前无法从交易所读取您的余额。未下任何订单。请稍后再试。",
        "fr": "Impossible de lire votre solde sur l'exchange pour le moment. Rien n'a été placé. Réessayez dans un instant.",
        "ar": "تعذرت قراءة رصيدك من المنصة الآن. لم يتم وضع أي أمر. حاول مرة أخرى بعد قليل.",
        "ru": "Сейчас не удалось прочитать ваш баланс на бирже. Ничего не размещено. Попробуйте ещё раз через минуту.",
        "ko": "지금 거래소에서 잔고를 읽을 수 없습니다. 아무 주문도 제출되지 않았습니다. 잠시 후 다시 시도하세요.",
    },
    "This is below the exchange's minimum order size for {product}, so nothing was placed. Use a larger size, or close the whole position.": {
        "zh": "该数量低于交易所对 {product} 的最小下单量，因此未下单。请使用更大的数量，或平掉整个仓位。",
        "fr": "Cette taille est inférieure au minimum de l'exchange pour {product}, rien n'a donc été placé. Utilisez une taille plus grande ou fermez toute la position.",
        "ar": "هذا أقل من الحد الأدنى لحجم الأمر في المنصة لـ {product}، لذلك لم يتم وضع أي أمر. استخدم حجماً أكبر أو أغلق المركز بالكامل.",
        "ru": "Это меньше минимального размера ордера биржи для {product}, поэтому ничего не размещено. Укажите больший размер или закройте всю позицию.",
        "ko": "{product}의 거래소 최소 주문 수량보다 작아 아무 주문도 제출되지 않았습니다. 더 큰 수량을 사용하거나 포지션 전체를 종료하세요.",
    },
    "This is below the exchange's minimum order size for {product}, so nothing was placed. Use a larger size.": {
        "zh": "该数量低于交易所对 {product} 的最小下单量，因此未下单。请使用更大的数量。",
        "fr": "Cette taille est inférieure au minimum de l'exchange pour {product}, rien n'a donc été placé. Utilisez une taille plus grande.",
        "ar": "هذا أقل من الحد الأدنى لحجم الأمر في المنصة لـ {product}، لذلك لم يتم وضع أي أمر. استخدم حجماً أكبر.",
        "ru": "Это меньше минимального размера ордера биржи для {product}, поэтому ничего не размещено. Укажите больший размер.",
        "ko": "{product}의 거래소 최소 주문 수량보다 작아 아무 주문도 제출되지 않았습니다. 더 큰 수량을 사용하세요.",
    },
    "Take profit and stop loss must be prices greater than zero. Nothing was placed.": {
        "zh": "止盈和止损必须是大于零的价格。未下任何订单。",
        "fr": "Le take profit et le stop loss doivent être des prix supérieurs à zéro. Rien n'a été placé.",
        "ar": "يجب أن يكون جني الأرباح ووقف الخسارة سعرين أكبر من الصفر. لم يتم وضع أي أمر.",
        "ru": "Тейк-профит и стоп-лосс должны быть ценами больше нуля. Ничего не размещено.",
        "ko": "테이크프로핏과 스탑로스는 0보다 큰 가격이어야 합니다. 아무 주문도 제출되지 않았습니다.",
    },
    "Could not read the current price to check your take profit and stop loss. Nothing was placed. Please try again in a moment.": {
        "zh": "无法读取当前价格来检查您的止盈和止损。未下任何订单。请稍后再试。",
        "fr": "Impossible de lire le prix actuel pour vérifier votre take profit et votre stop loss. Rien n'a été placé. Réessayez dans un instant.",
        "ar": "تعذرت قراءة السعر الحالي للتحقق من جني الأرباح ووقف الخسارة. لم يتم وضع أي أمر. حاول مرة أخرى بعد قليل.",
        "ru": "Не удалось прочитать текущую цену для проверки тейк-профита и стоп-лосса. Ничего не размещено. Попробуйте ещё раз через минуту.",
        "ko": "테이크프로핏과 스탑로스를 확인할 현재 가격을 읽을 수 없습니다. 아무 주문도 제출되지 않았습니다. 잠시 후 다시 시도하세요.",
    },
    "Could not find the isolated position yet. Set the take profit from Portfolio.": {
        "zh": "尚未找到该逐仓仓位。请在投资组合中设置止盈。",
        "fr": "Position isolée introuvable pour le moment. Définissez le take profit depuis le Portefeuille.",
        "ar": "لم يتم العثور على المركز المعزول بعد. اضبط جني الأرباح من المحفظة.",
        "ru": "Изолированная позиция пока не найдена. Установите тейк-профит в разделе «Портфель».",
        "ko": "격리 포지션을 아직 찾을 수 없습니다. 포트폴리오에서 테이크프로핏을 설정하세요.",
    },
    "Take profit {level} must be above the current price {mark} for a long. Nothing was placed.": {
        "zh": "对于多头，止盈 {level} 必须高于当前价格 {mark}。未下任何订单。",
        "fr": "Le take profit {level} doit être supérieur au prix actuel {mark} pour un long. Rien n'a été placé.",
        "ar": "يجب أن يكون جني الأرباح {level} أعلى من السعر الحالي {mark} لمركز الشراء (Long). لم يتم وضع أي أمر.",
        "ru": "Тейк-профит {level} должен быть выше текущей цены {mark} для лонга. Ничего не размещено.",
        "ko": "롱의 경우 테이크프로핏 {level}은(는) 현재 가격 {mark}보다 높아야 합니다. 아무 주문도 제출되지 않았습니다.",
    },
    "Take profit {level} must be below the current price {mark} for a short. Nothing was placed.": {
        "zh": "对于空头，止盈 {level} 必须低于当前价格 {mark}。未下任何订单。",
        "fr": "Le take profit {level} doit être inférieur au prix actuel {mark} pour un short. Rien n'a été placé.",
        "ar": "يجب أن يكون جني الأرباح {level} أقل من السعر الحالي {mark} لمركز البيع (Short). لم يتم وضع أي أمر.",
        "ru": "Тейк-профит {level} должен быть ниже текущей цены {mark} для шорта. Ничего не размещено.",
        "ko": "숏의 경우 테이크프로핏 {level}은(는) 현재 가격 {mark}보다 낮아야 합니다. 아무 주문도 제출되지 않았습니다.",
    },
    "Stop loss {level} must be below the current price {mark} for a long. Nothing was placed.": {
        "zh": "对于多头，止损 {level} 必须低于当前价格 {mark}。未下任何订单。",
        "fr": "Le stop loss {level} doit être inférieur au prix actuel {mark} pour un long. Rien n'a été placé.",
        "ar": "يجب أن يكون وقف الخسارة {level} أقل من السعر الحالي {mark} لمركز الشراء (Long). لم يتم وضع أي أمر.",
        "ru": "Стоп-лосс {level} должен быть ниже текущей цены {mark} для лонга. Ничего не размещено.",
        "ko": "롱의 경우 스탑로스 {level}은(는) 현재 가격 {mark}보다 낮아야 합니다. 아무 주문도 제출되지 않았습니다.",
    },
    "Stop loss {level} must be above the current price {mark} for a short. Nothing was placed.": {
        "zh": "对于空头，止损 {level} 必须高于当前价格 {mark}。未下任何订单。",
        "fr": "Le stop loss {level} doit être supérieur au prix actuel {mark} pour un short. Rien n'a été placé.",
        "ar": "يجب أن يكون وقف الخسارة {level} أعلى من السعر الحالي {mark} لمركز البيع (Short). لم يتم وضع أي أمر.",
        "ru": "Стоп-лосс {level} должен быть выше текущей цены {mark} для шорта. Ничего не размещено.",
        "ko": "숏의 경우 스탑로스 {level}은(는) 현재 가격 {mark}보다 높아야 합니다. 아무 주문도 제출되지 않았습니다.",
    },
    "Trade Failed": {
        "zh": "交易失败",
        "fr": "Échec de la transaction",
        "ar": "فشل التداول",
        "ru": "Сделка не удалась",
        "ko": "거래 실패",
    },
    "Type": {
        "zh": "类型",
        "fr": "Type",
        "ar": "النوع",
        "ru": "Тип",
        "ko": "유형",
    },
    "Unknown": {
        "zh": "未知",
        "fr": "Inconnu",
        "ar": "غير معروف",
        "ru": "Неизвестно",
        "ko": "알 수 없음",
    },
    "Unknown error": {
        "zh": "未知错误",
        "fr": "Erreur inconnue",
        "ar": "خطأ غير معروف",
        "ru": "Неизвестная ошибка",
        "ko": "알 수 없는 오류",
    },
    "Wallet not found\\. Use /start first\\.": {
        "zh": "未找到钱包。请先使用 /start。",
        "fr": "Portefeuille introuvable\\. Utilisez /start d'abord\\.",
        "ar": "المحفظة غير موجودة\\. استخدم /start أولاً\\.",
        "ru": "Кошелёк не найден\\. Сначала используйте /start\\.",
        "ko": "지갑을 찾을 수 없습니다\\. 먼저 /start를 사용하세요\\.",
    },
    "and": {
        "zh": "和",
        "fr": "et",
        "ar": "و",
        "ru": "и",
        "ko": "및",
    },
    "index": {
        "zh": "指数",
        "fr": "index",
        "ar": "مؤشر",
        "ru": "индекс",
        "ko": "인덱스",
    },
    "more": {
        "zh": "更多",
        "fr": "de plus",
        "ar": "أخرى",
        "ru": "ещё",
        "ko": "더",
    },
    "order(s)": {
        "zh": "笔订单",
        "fr": "ordre(s)",
        "ar": "أمر(أوامر)",
        "ru": "ордер(ов)",
        "ko": "건",
    },
    "updated": {
        "zh": "已更新",
        "fr": "mis à jour",
        "ar": "تم التحديث",
        "ru": "обновлена",
        "ko": "업데이트됨",
    },
    "💼 *Wallet Vault*": {
        "zh": "💼 *钱包*",
        "fr": "💼 *Coffre Wallet*",
        "ar": "💼 *المحفظة*",
        "ru": "💼 *Кошелёк*",
        "ko": "💼 *월렛*",
    },
    "📁 *Portfolio Deck*": {
        "zh": "📁 *投资组合面板*",
        "fr": "📁 *Tableau de bord Portefeuille*",
        "ar": "📁 *لوحة المحفظة*",
        "ru": "📁 *Портфель*",
        "ko": "📁 *포트폴리오 현황*",
    },
    "📋 *Open Positions*": {
        "zh": "📋 *持仓*",
        "fr": "📋 *Positions ouvertes*",
        "ar": "📋 *المراكز المفتوحة*",
        "ru": "📋 *Открытые позиции*",
        "ko": "📋 *열린 포지션*",
    },
    "No open positions\\.": {
        "zh": "暂无持仓。",
        "fr": "Aucune position ouverte\\.",
        "ar": "لا توجد مراكز مفتوحة\\.",
        "ru": "Открытых позиций нет\\.",
        "ko": "열린 포지션이 없습니다\\.",
    },
    "uPnL": {
        "zh": "未实现盈亏",
        "fr": "PnL latent",
        "ar": "الربح/الخسارة غير المحققة",
        "ru": "Нереализ. PnL",
        "ko": "미실현 손익",
    },
    "Position size": {
        "zh": "仓位大小",
        "fr": "Taille de position",
        "ar": "حجم المركز",
        "ru": "Размер позиции",
        "ko": "포지션 크기",
    },
    "position(s)": {
        "zh": "个仓位",
        "fr": "position(s)",
        "ar": "مركز/مراكز",
        "ru": "поз.",
        "ko": "포지션",
    },
    "Limit price": {
        "zh": "限价",
        "fr": "Prix limite",
        "ar": "سعر الحد",
        "ru": "Лимитная цена",
        "ko": "지정가",
    },
    "🔔 *Alert Engine*": {
        "zh": "🔔 *警报引擎*",
        "fr": "🔔 *Moteur d'alertes*",
        "ar": "🔔 *محرك التنبيهات*",
        "ru": "🔔 *Система оповещений*",
        "ko": "🔔 *알림 엔진*",
    },
    "Alert not found.": {
        "zh": "未找到警报。",
        "fr": "Alerte introuvable.",
        "ar": "التنبيه غير موجود.",
        "ru": "Оповещение не найдено.",
        "ko": "알림을 찾을 수 없습니다.",
    },
    "Failed to create alert.": {
        "zh": "创建警报失败。",
        "fr": "Échec de la création de l'alerte.",
        "ar": "فشل في إنشاء التنبيه.",
        "ru": "Не удалось создать оповещение.",
        "ko": "알림 생성 실패.",
    },
    "User not found.": {
        "zh": "未找到用户。",
        "fr": "Utilisateur introuvable.",
        "ar": "المستخدم غير موجود.",
        "ru": "Пользователь не найден.",
        "ko": "사용자를 찾을 수 없습니다.",
    },
    "User not found. Use /start first.": {
        "zh": "未找到用户。请先使用 /start。",
        "fr": "Utilisateur introuvable. Utilisez /start d'abord.",
        "ar": "المستخدم غير موجود. استخدم /start أولاً.",
        "ru": "Пользователь не найден. Сначала используйте /start.",
        "ko": "사용자를 찾을 수 없습니다. 먼저 /start를 사용하세요.",
    },
    "Wallet not linked. Use the Wallet button to connect your wallet (Linked Signer).": {
        "zh": "钱包未连接。请使用钱包按钮连接您的钱包（关联签名者）。",
        "fr": "Portefeuille non lié. Utilisez le bouton Wallet pour connecter votre portefeuille (Signer lié).",
        "ar": "المحفظة غير مرتبطة. استخدم زر المحفظة لربط محفظتك (الموقع المرتبط).",
        "ru": "Кошелёк не привязан. Используйте кнопку Кошелёк для подключения (Привязанный подписант).",
        "ko": "지갑이 연결되지 않았습니다. 지갑 버튼을 사용하여 지갑을 연결하세요 (연결된 서명자).",
    },
    "⚠️ Choose: conservative, balanced, or aggressive": {
        "zh": "⚠️ 请选择：conservative、balanced 或 aggressive",
        "fr": "⚠️ Choisissez : conservative, balanced ou aggressive",
        "ar": "⚠️ اختر: conservative أو balanced أو aggressive",
        "ru": "⚠️ Выберите: conservative, balanced или aggressive",
        "ko": "⚠️ 선택하세요: conservative, balanced, aggressive",
    },
    "⚠️ I couldn't generate an answer\\. Please try again\\.": {
        "zh": "⚠️ 无法生成回答。请重试。",
        "fr": "⚠️ Je n'ai pas pu générer de réponse\\. Veuillez réessayer\\.",
        "ar": "⚠️ لم أتمكن من توليد إجابة\\. يرجى المحاولة مرة أخرى\\.",
        "ru": "⚠️ Не удалось сгенерировать ответ\\. Попробуйте ещё раз\\.",
        "ko": "⚠️ 답변을 생성할 수 없습니다\\. 다시 시도해 주세요\\.",
    },
    "⚠️ Invalid value\\. Please enter a number\\. Example: `1\\.2`": {
        "zh": "⚠️ 无效值。请输入数字。示例：`1.2`",
        "fr": "⚠️ Valeur invalide\\. Veuillez entrer un nombre\\. Exemple : `1\\.2`",
        "ar": "⚠️ قيمة غير صالحة\\. يرجى إدخال رقم\\. مثال: `1\\.2`",
        "ru": "⚠️ Неверное значение\\. Введите число\\. Пример: `1\\.2`",
        "ko": "⚠️ 잘못된 값입니다\\. 숫자를 입력하세요\\. 예: `1\\.2`",
    },
    "⚠️ Please enter a number\\.": {
        "zh": "⚠️ 请输入数字。",
        "fr": "⚠️ Veuillez entrer un nombre\\.",
        "ar": "⚠️ يرجى إدخال رقم\\.",
        "ru": "⚠️ Введите число\\.",
        "ko": "⚠️ 숫자를 입력하세요\\.",
    },
    "⚠️ Something went wrong answering your question\\. Please try again\\.": {
        "zh": "⚠️ 回答您的问题时出错。请重试。",
        "fr": "⚠️ Une erreur est survenue en répondant à votre question\\. Veuillez réessayer\\.",
        "ar": "⚠️ حدث خطأ أثناء الإجابة على سؤالك\\. يرجى المحاولة مرة أخرى\\.",
        "ru": "⚠️ Произошла ошибка при ответе на ваш вопрос\\. Попробуйте ещё раз\\.",
        "ko": "⚠️ 질문에 답변하는 중 오류가 발생했습니다\\. 다시 시도해 주세요\\.",
    },
    "⚠️ TP: 0\\.3\\-20%, SL: 0\\.3\\-10%": {
        "zh": "⚠️ TP：0\\.3\\-20%，SL：0\\.3\\-10%",
        "fr": "⚠️ TP : 0\\.3\\-20%, SL : 0\\.3\\-10%",
        "ar": "⚠️ TP: 0\\.3\\-20%، SL: 0\\.3\\-10%",
        "ru": "⚠️ TP: 0\\.3\\-20%, SL: 0\\.3\\-10%",
        "ko": "⚠️ TP: 0\\.3\\-20%, SL: 0\\.3\\-10%",
    },
    "✏️ *Set TP/SL*\n\nEnter as `TP,SL` \\(example: `2.0,1.5`\\)": {
        "zh": "✏️ *设置 TP/SL*\n\n请输入 `TP,SL`（示例：`2.0,1.5`）",
        "fr": "✏️ *Définir TP/SL*\n\nEntrez sous forme `TP,SL` \\(exemple : `2.0,1.5`\\)",
        "ar": "✏️ *تعيين TP/SL*\n\nأدخل كـ `TP,SL` \\(مثال: `2.0,1.5`\\)",
        "ru": "✏️ *Установить TP/SL*\n\nВведите как `TP,SL` \\(пример: `2.0,1.5`\\)",
        "ko": "✏️ *TP/SL 설정*\n\n`TP,SL` 형식으로 입력하세요 \\(예: `2.0,1.5`\\)",
    },
    "❌ That doesn't look right. Send your main wallet address — starts with 0x followed by 40 hex characters.": {
        "zh": "❌ 格式不正确。请发送您的主钱包地址——以 0x 开头，后跟 40 个十六进制字符。",
        "fr": "❌ Cela ne semble pas correct. Envoyez votre adresse de portefeuille principal — commence par 0x suivi de 40 caractères hexadécimaux.",
        "ar": "❌ لا يبدو صحيحاً. أرسل عنوان محفظتك الرئيسية — يبدأ بـ 0x متبوعاً بـ 40 حرفاً سداسياً عشرياً.",
        "ru": "❌ Похоже, что-то не так. Отправьте адрес основного кошелька — начинается с 0x, за которым следуют 40 шестнадцатеричных символов.",
        "ko": "❌ 올바르지 않습니다. 메인 지갑 주소를 보내주세요 — 0x로 시작하고 40개의 16진수 문자가 따릅니다.",
    },
    "⚠️ Setup incomplete\\. Resume onboarding at *{step}*\\.": {
        "zh": "⚠️ 设置未完成。请在 *{step}* 继续。",
        "fr": "⚠️ Configuration incomplète\\. Reprenez à *{step}*\\.",
        "ar": "⚠️ الإعداد غير مكتمل\\. تابع عند *{step}*\\.",
        "ru": "⚠️ Настройка не завершена\\. Продолжите на *{step}*\\.",
        "ko": "⚠️ 설정이 완료되지 않았습니다\\. *{step}*에서 계속하세요\\.",
    },
    "Unknown product '{product}'.": {
        "zh": "未知产品 '{product}'。",
        "fr": "Produit inconnu '{product}'.",
        "ar": "منتج غير معروف '{product}'.",
        "ru": "Неизвестный продукт '{product}'.",
        "ko": "알 수 없는 상품 '{product}'.",
    },
    "Unknown condition '{condition}'. Use: above, below": {
        "zh": "未知条件 '{condition}'。请使用：above、below",
        "fr": "Condition inconnue '{condition}'. Utilisez : above, below",
        "ar": "شرط غير معروف '{condition}'. استخدم: above أو below",
        "ru": "Неизвестное условие '{condition}'. Используйте: above, below",
        "ko": "알 수 없는 조건 '{condition}'. above 또는 below를 사용하세요",
    },
    "Alert #{alert_id} deleted.": {
        "zh": "警报 #{alert_id} 已删除。",
        "fr": "Alerte #{alert_id} supprimée.",
        "ar": "تم حذف التنبيه #{alert_id}.",
        "ru": "Оповещение #{alert_id} удалено.",
        "ko": "알림 #{alert_id} 삭제됨.",
    },
    "{network} wallet unlinked. You can link again via Wallet button.": {
        "zh": "{network} 钱包已解绑。可通过钱包按钮重新连接。",
        "fr": "Portefeuille {network} dissocié. Vous pouvez relier via le bouton Wallet.",
        "ar": "تم إلغاء ربط محفظة {network}. يمكنك الربط مجدداً عبر زر المحفظة.",
        "ru": "Кошелёк {network} отвязан. Вы можете привязать снова через кнопку Кошелёк.",
        "ko": "{network} 지갑 연결이 해제되었습니다. 지갑 버튼으로 다시 연결할 수 있습니다.",
    },
    "✅ Key reset! Your stored signer has been cleared. Tap 👛 Wallet to link a new 1CT key.": {
        "zh": "✅ 密钥已重置！存储的签名者已清除。点击 👛 钱包连接新的 1CT 密钥。",
        "fr": "✅ Clé réinitialisée ! Votre signataire stocké a été effacé. Appuyez sur 👛 Wallet pour lier une nouvelle clé 1CT.",
        "ar": "✅ تمت إعادة تعيين المفتاح! تم مسح المُوقّع المخزن. اضغط على 👛 المحفظة لربط مفتاح 1CT جديد.",
        "ru": "✅ Ключ сброшен! Сохранённый подписант удалён. Нажмите 👛 Кошелёк, чтобы привязать новый ключ 1CT.",
        "ko": "✅ 키가 초기화되었습니다! 저장된 서명자가 삭제되었습니다. 👛 월렛을 눌러 새 1CT 키를 연결하세요.",
    },
    # -- strategy cards: sizes, limits and presets as they will run --
    "*Standard preset applied*\n✅ Preset overrides cleared, leverage is now *{lev}*\\. Position \\= *{position}* \\(margin × leverage\\)\\. Pick a Lev button to change it\\.": {
        "zh": "*已应用标准预设*\n✅ 预设覆盖已清除，当前杠杆为 *{lev}*。仓位 \\= *{position}* \\(保证金 × 杠杆\\)。点击 Lev 按钮可更改。",
        "fr": "*Préréglage Standard appliqué*\n✅ Réglages du préréglage effacés, le levier est maintenant de *{lev}*\\. Position \\= *{position}* \\(marge × levier\\)\\. Choisissez un bouton Lev pour le changer\\.",
        "ar": "*تم تطبيق الإعداد القياسي*\n✅ أُزيلت قيم الإعداد السابق، والرافعة الآن *{lev}*\\. حجم المركز \\= *{position}* \\(الهامش × الرافعة\\)\\. اختر زر Lev للتغيير\\.",
        "ru": "*Применён пресет Standard*\n✅ Значения пресета сброшены, плечо теперь *{lev}*\\. Позиция \\= *{position}* \\(маржа × плечо\\)\\. Нажмите кнопку Lev, чтобы изменить\\.",
        "ko": "*Standard 프리셋 적용됨*\n✅ 프리셋 값이 해제되었고 현재 레버리지는 *{lev}*입니다\\. 포지션 \\= *{position}* \\(마진 × 레버리지\\)\\. 변경하려면 Lev 버튼을 누르세요\\.",
    },
    "Now in force: stop *{sl}* and take profit *{tp}* of margin, levels *{levels}*, spread *{spread}*\\.": {
        "zh": "当前生效：止损为保证金的 *{sl}*，止盈为保证金的 *{tp}*，层数 *{levels}*，价差 *{spread}*。",
        "fr": "En vigueur : stop *{sl}* et take profit *{tp}* de la marge, niveaux *{levels}*, spread *{spread}*\\.",
        "ar": "القيم السارية الآن: وقف الخسارة *{sl}* وجني الربح *{tp}* من الهامش، المستويات *{levels}*، السبريد *{spread}*\\.",
        "ru": "Сейчас действует: стоп *{sl}* и тейк\\-профит *{tp}* от маржи, уровни *{levels}*, спред *{spread}*\\.",
        "ko": "현재 적용: 손절 마진의 *{sl}*, 익절 마진의 *{tp}*, 레벨 *{levels}*, 스프레드 *{spread}*\\.",
    },
    "⚠️ Cycle size *{cycle}* opens up to *{position}*, but the stop, take profit and start check use your *{margin}* margin\\. Set the margin again to make them match\\.": {
        "zh": "⚠️ 每轮金额 *{cycle}* 最多会开出 *{position}* 的仓位，但止损、止盈和启动检查使用的是您的 *{margin}* 保证金。请重新设置保证金以使两者一致。",
        "fr": "⚠️ La taille de cycle *{cycle}* ouvre jusqu'à *{position}*, mais le stop, le take profit et le contrôle de démarrage utilisent votre marge de *{margin}*\\. Redéfinissez la marge pour les aligner\\.",
        "ar": "⚠️ حجم الدورة *{cycle}* يفتح مركزاً يصل إلى *{position}*، لكن وقف الخسارة وجني الربح وفحص البدء تعتمد على هامشك *{margin}*\\. أعد ضبط الهامش ليتطابقا\\.",
        "ru": "⚠️ Размер цикла *{cycle}* открывает до *{position}*, но стоп, тейк\\-профит и проверка при старте считаются от вашей маржи *{margin}*\\. Задайте маржу заново, чтобы они совпали\\.",
        "ko": "⚠️ 사이클 크기 *{cycle}* 는 최대 *{position}* 까지 포지션을 열지만, 손절, 익절, 시작 점검은 마진 *{margin}* 기준입니다\\. 두 값을 맞추려면 마진을 다시 설정하세요\\.",
    },
    "Stops at a net loss of *{loss}* \\({pct} of {margin} margin\\)": {
        "zh": "净亏损达到 *{loss}* 时停止 \\({margin} 保证金的 {pct}\\)",
        "fr": "S'arrête à une perte nette de *{loss}* \\({pct} de {margin} de marge\\)",
        "ar": "يتوقف عند خسارة صافية قدرها *{loss}* \\({pct} من هامش {margin}\\)",
        "ru": "Остановка при чистом убытке *{loss}* \\({pct} от маржи {margin}\\)",
        "ko": "순손실 *{loss}* 에서 중지 \\(마진 {margin} 의 {pct}\\)",
    },
    "⚠️ Recommended balance: about *{total}* \\({leg} to buy the spot leg plus {leg} margin for the 1x short\\)\\. With less, one of the legs may not open\\.": {
        "zh": "⚠️ 建议余额：约 *{total}* \\(买入现货 {leg}，另加 1x 空单保证金 {leg}\\)。余额不足时，其中一腿可能无法开仓。",
        "fr": "⚠️ Solde recommandé : environ *{total}* \\({leg} pour acheter le spot plus {leg} de marge pour le short 1x\\)\\. Avec moins, une des jambes peut ne pas s'ouvrir\\.",
        "ar": "⚠️ الرصيد الموصى به: حوالي *{total}* \\({leg} لشراء الجزء الفوري و {leg} هامشاً للبيع على المكشوف 1x\\)\\. برصيد أقل قد لا يُفتح أحد الجزأين\\.",
        "ru": "⚠️ Рекомендуемый баланс: около *{total}* \\({leg} на покупку спота и {leg} маржи для шорта 1x\\)\\. Если меньше, одна из ног может не открыться\\.",
        "ko": "⚠️ 권장 잔액: 약 *{total}* \\(현물 매수 {leg} \\+ 1x 숏 마진 {leg}\\)\\. 이보다 적으면 한쪽 레그가 열리지 않을 수 있습니다\\.",
    },
    "ℹ️ Nothing is waiting for a confirm\\. Send the request again\\.": {
        "zh": "ℹ️ 当前没有需要确认的操作。请重新发送请求。",
        "fr": "ℹ️ Rien n'attend de confirmation\\. Renvoyez la demande\\.",
        "ar": "ℹ️ لا يوجد ما ينتظر التأكيد\\. أرسل الطلب مرة أخرى\\.",
        "ru": "ℹ️ Нет действий, ожидающих подтверждения\\. Отправьте запрос ещё раз\\.",
        "ko": "ℹ️ 확인을 기다리는 요청이 없습니다\\. 요청을 다시 보내 주세요\\.",
    },
    "The bot is restarting. Nothing was started - please try again in a minute.": {
        "zh": "机器人正在重启，未启动任何策略。请一分钟后再试。",
        "fr": "Le bot redémarre. Rien n'a été lancé : réessayez dans une minute.",
        "ar": "يتم إعادة تشغيل البوت. لم يبدأ أي شيء، يرجى المحاولة مرة أخرى بعد دقيقة.",
        "ru": "Бот перезапускается. Ничего не запущено, попробуйте снова через минуту.",
        "ko": "봇이 다시 시작되는 중입니다. 아무것도 시작되지 않았습니다. 1분 후에 다시 시도해 주세요.",
    },
    "Your copied {product} position is below the exchange's minimum order size, and you hold more {product} "
    "outside this copy. It is still open. Close the whole {product} position to end it.": {
        "zh": "您跟单的 {product} 仓位低于交易所的最小下单量，而您在跟单之外还持有更多 {product}。该仓位仍未平仓。请平掉整个 {product} 仓位以结束它。",
        "fr": "Votre position {product} copiée est inférieure à la taille minimale d'ordre de la plateforme, et vous détenez davantage de {product} en dehors de cette copie. Elle est toujours ouverte. Fermez toute la position {product} pour y mettre fin.",
        "ar": "مركز {product} المنسوخ أصغر من الحد الأدنى لحجم الأمر في المنصة، ولديك المزيد من {product} خارج هذا النسخ. لا يزال المركز مفتوحًا. أغلق مركز {product} بالكامل لإنهائه.",
        "ru": "Скопированная позиция {product} меньше минимального размера ордера биржи, и у вас есть ещё {product} вне этого копирования. Она всё ещё открыта. Закройте всю позицию {product}, чтобы завершить её.",
        "ko": "복사된 {product} 포지션이 거래소의 최소 주문 수량보다 작고, 이 복사 외에도 {product}을(를) 더 보유하고 있습니다. 포지션은 아직 열려 있습니다. 종료하려면 {product} 포지션 전체를 청산하세요.",
    },
    "ℹ️ POV is on: the run may use less than this size, and fewer levels\\.": {
        "zh": "ℹ️ 已开启 POV：运行时使用的规模和档位可能少于此处显示。",
        "fr": "ℹ️ POV est activé : le bot peut utiliser une taille inférieure et moins de niveaux\\.",
        "ar": "ℹ️ وضع POV مفعّل: قد يستخدم التشغيل حجمًا أقل ومستويات أقل\\.",
        "ru": "ℹ️ POV включён: бот может использовать меньший объём и меньше уровней\\.",
        "ko": "ℹ️ POV가 켜져 있어 실제 실행에서는 더 작은 규모와 더 적은 레벨을 사용할 수 있습니다\\.",
    },
    "{spread} bp (runs at {step} bp in this mode)": {
        "zh": "{spread} bp（此模式下按 {step} bp 运行）",
        "fr": "{spread} bp (tourne à {step} bp dans ce mode)",
        "ar": "{spread} bp (يعمل عند {step} bp في هذا الوضع)",
        "ru": "{spread} bp (в этом режиме работает на {step} bp)",
        "ko": "{spread} bp (이 모드에서는 {step} bp로 실행)",
    },
    "▶ Open start card": {
        "zh": "▶ 打开启动卡片",
        "fr": "▶ Ouvrir la carte de démarrage",
        "ar": "▶ فتح بطاقة البدء",
        "ru": "▶ Открыть карточку запуска",
        "ko": "▶ 시작 카드 열기",
    },
    "Stop loss: *{sl}* · Take profit: *{tp}*": {
        "zh": "止损：*{sl}* · 止盈：*{tp}*",
        "fr": "Stop loss : *{sl}* · Take profit : *{tp}*",
        "ar": "وقف الخسارة: *{sl}* · جني الأرباح: *{tp}*",
        "ru": "Стоп\\-лосс: *{sl}* · Тейк\\-профит: *{tp}*",
        "ko": "손절: *{sl}* · 익절: *{tp}*",
    },
    "Stop loss and take profit are a percentage of the size of one leg\\. They count the result of both legs "
    "with funding and all fees, over every cycle\\. When one is reached, both legs are closed\\.": {
        "zh": "止损和止盈按单腿规模的百分比计算。它们统计所有轮次中两条腿的总结果，包含资金费和全部手续费。达到任一限额时，两条腿都会平仓。",
        "fr": "Le stop loss et le take profit sont un pourcentage de la taille d'une jambe\\. Ils comptent le résultat des deux jambes, financement et tous les frais compris, sur tous les cycles\\. Quand l'un est atteint, les deux jambes sont fermées\\.",
        "ar": "وقف الخسارة وجني الأرباح نسبة مئوية من حجم الجزء الواحد\\. يحتسبان نتيجة الجزأين معًا مع التمويل وجميع الرسوم على مدى كل الدورات\\. عند بلوغ أحدهما يُغلق الجزآن\\.",
        "ru": "Стоп\\-лосс и тейк\\-профит считаются в процентах от размера одной ноги\\. Учитывается общий результат обеих ног с фандингом и всеми комиссиями за все циклы\\. При достижении любого из них закрываются обе ноги\\.",
        "ko": "손절과 익절은 한쪽 레그 크기의 백분율입니다\\. 모든 사이클에 걸쳐 펀딩과 모든 수수료를 포함한 두 레그의 결과를 계산합니다\\. 둘 중 하나에 도달하면 두 레그가 모두 청산됩니다\\.",
    },
    "Your exits stay as they are: stop loss *{sl}*, take profit *{tp}*\\.": {
        "zh": "你的退出设置保持不变：止损 *{sl}*，止盈 *{tp}*\\.",
        "fr": "Vos sorties restent inchangées : stop loss *{sl}*, take profit *{tp}*\\.",
        "ar": "إعدادات الخروج تبقى كما هي: وقف الخسارة *{sl}*، جني الأرباح *{tp}*\\.",
        "ru": "Ваши уровни выхода не меняются: стоп\\-лосс *{sl}*, тейк\\-профит *{tp}*\\.",
        "ko": "종료 설정은 그대로 유지됩니다: 손절 *{sl}*, 익절 *{tp}*\\.",
    },
    "ℹ️ This change applies from the next Start\\.": {
        "zh": "ℹ️ 此更改从下次启动起生效。",
        "fr": "ℹ️ Ce changement s'applique au prochain démarrage\\.",
        "ar": "ℹ️ يسري هذا التغيير من التشغيل التالي\\.",
        "ru": "ℹ️ Изменение вступит в силу со следующего запуска\\.",
        "ko": "ℹ️ 이 변경은 다음 시작부터 적용됩니다\\.",
    },
    "⚠️ Enter 1 minute or more, or `0` to run until you stop it\\.": {
        "zh": "⚠️ 请输入 1 分钟或更长时间，或输入 `0` 一直运行到您停止为止。",
        "fr": "⚠️ Entrez 1 minute ou plus, ou `0` pour tourner jusqu'à l'arrêt manuel\\.",
        "ar": "⚠️ أدخل دقيقة واحدة أو أكثر، أو `0` للتشغيل حتى توقفه بنفسك\\.",
        "ru": "⚠️ Введите 1 минуту или больше либо `0`, чтобы работать до ручной остановки\\.",
        "ko": "⚠️ 1분 이상을 입력하거나, 직접 중지할 때까지 실행하려면 `0` 을 입력하세요\\.",
    },
    "{spread} bp (runs at {step} bp, the minimum step)": {
        "zh": "{spread} bp（实际以最小步长 {step} bp 运行）",
        "fr": "{spread} bp (appliqué à {step} bp, le pas minimum)",
        "ar": "{spread} bp (يعمل عند {step} bp، وهو أصغر خطوة)",
        "ru": "{spread} bp (работает с {step} bp, минимальный шаг)",
        "ko": "{spread} bp (최소 간격인 {step} bp로 실행)",
    },
    # -- strategy cards: what a config button changed, and what a start needs --
    "⚠️ Start needs about *{total}* available \\({margin} margin \\+ {buffer} buffer\\)\\.": {
        "zh": "⚠️ 启动需要约 *{total}* 可用余额 \\(保证金 {margin} \\+ 缓冲 {buffer}\\)。",
        "fr": "⚠️ Le démarrage demande environ *{total}* disponibles \\({margin} de marge \\+ {buffer} de réserve\\)\\.",
        "ar": "⚠️ يحتاج البدء إلى نحو *{total}* متاحة \\({margin} هامش \\+ {buffer} احتياطي\\)\\.",
        "ru": "⚠️ Для запуска нужно около *{total}* доступных средств \\({margin} маржи \\+ {buffer} запаса\\)\\.",
        "ko": "⚠️ 시작하려면 약 *{total}* 의 사용 가능 잔액이 필요합니다 \\(마진 {margin} \\+ 여유분 {buffer}\\)\\.",
    },
    "{interval} (runs every {pace})": {
        "zh": "{interval}（实际每 {pace} 运行一次）",
        "fr": "{interval} (s'exécute toutes les {pace})",
        "ar": "{interval} (يعمل كل {pace})",
        "ru": "{interval} (работает каждые {pace})",
        "ko": "{interval} (실제 {pace} 마다 실행)",
    },
    "Interval: *{interval}*": {
        "zh": "间隔：*{interval}*",
        "fr": "Intervalle : *{interval}*",
        "ar": "الفاصل الزمني: *{interval}*",
        "ru": "Интервал: *{interval}*",
        "ko": "간격: *{interval}*",
    },
    "Fast\\-move pause: *off*": {
        "zh": "急变暂停：*关闭*",
        "fr": "Pause sur mouvement rapide : *désactivée*",
        "ar": "الإيقاف المؤقت عند الحركة السريعة: *متوقف*",
        "ru": "Пауза при резком движении: *выкл\\.*",
        "ko": "급변동 일시정지: *꺼짐*",
    },
    "Fast\\-move pause: *{move}* in one cycle": {
        "zh": "急变暂停：单个周期内波动 *{move}*",
        "fr": "Pause sur mouvement rapide : *{move}* en un cycle",
        "ar": "الإيقاف المؤقت عند الحركة السريعة: *{move}* في دورة واحدة",
        "ru": "Пауза при резком движении: *{move}* за один цикл",
        "ko": "급변동 일시정지: 한 사이클에 *{move}*",
    },
    "Curve: *{curve}* \\(used in Fill\\-anchored mode only\\)": {
        "zh": "曲线：*{curve}* \\(仅用于 Fill\\-anchored 模式\\)",
        "fr": "Courbe : *{curve}* \\(uniquement en mode Fill\\-anchored\\)",
        "ar": "المنحنى: *{curve}* \\(يُستخدم في وضع Fill\\-anchored فقط\\)",
        "ru": "Кривая: *{curve}* \\(только в режиме Fill\\-anchored\\)",
        "ko": "커브: *{curve}* \\(Fill\\-anchored 모드에서만 사용\\)",
    },
    "Starting spread: *{spread}*": {
        "zh": "起始价差：*{spread}*",
        "fr": "Spread de départ : *{spread}*",
        "ar": "السبريد الابتدائي: *{spread}*",
        "ru": "Начальный спред: *{spread}*",
        "ko": "시작 스프레드: *{spread}*",
    },
    "🛑 *Session stop: {pct} of margin \\({usd}\\)*\nEvery round trip costs fees and spread\\. The bot stops and closes everything once the result of the run, net of fees and with the coins it holds, reaches *\\-{usd}*\\.": {
        "zh": "🛑 *运行止损：保证金的 {pct} \\({usd}\\)*\n每次买卖往返都要付出手续费和点差\\. 当本次运行的结果（扣除手续费并计入所持币）达到 *\\-{usd}* 时，机器人会停止并全部平仓\\.",
        "fr": "🛑 *Stop du run : {pct} de la marge \\({usd}\\)*\nChaque aller\\-retour coûte des frais et le spread\\. Le bot s'arrête et ferme tout dès que le résultat du run, net de frais et coins détenus compris, atteint *\\-{usd}*\\.",
        "ar": "🛑 *إيقاف التشغيل: {pct} من الهامش \\({usd}\\)*\nكل عملية شراء وبيع تكلّف رسومًا وفارق سعر\\. يتوقف البوت ويغلق كل شيء عندما تبلغ نتيجة التشغيل، بعد الرسوم ومع العملات المحتفظ بها، *\\-{usd}*\\.",
        "ru": "🛑 *Стоп запуска: {pct} от маржи \\({usd}\\)*\nКаждый цикл покупки и продажи стоит комиссий и спреда\\. Бот остановится и закроет всё, когда результат запуска за вычетом комиссий и с учётом удерживаемых монет достигнет *\\-{usd}*\\.",
        "ko": "🛑 *실행 손절: 마진의 {pct} \\({usd}\\)*\n매수·매도 한 번마다 수수료와 스프레드가 듭니다\\. 수수료를 빼고 보유 코인을 포함한 실행 결과가 *\\-{usd}* 에 도달하면 봇이 멈추고 모두 정리합니다\\.",
    },
    "Current run, margin {margin}:": {
        "zh": "当前运行，保证金 {margin}：",
        "fr": "Run en cours, marge {margin} :",
        "ar": "التشغيل الحالي، الهامش {margin}:",
        "ru": "Текущий запуск, маржа {margin}:",
        "ko": "현재 실행, 마진 {margin}:",
    },
    "Stop at *{stop}*, no take profit\\.": {
        "zh": "止损 *{stop}*，未设止盈\\.",
        "fr": "Arrêt à *{stop}*, sans take profit\\.",
        "ar": "إيقاف عند *{stop}*، دون جني أرباح\\.",
        "ru": "Стоп на *{stop}*, без тейк\\-профита\\.",
        "ko": "손절 *{stop}*, 익절 없음\\.",
    },
    "Stop at *{stop}*, take profit at *{target}*\\.": {
        "zh": "止损 *{stop}*，止盈 *{target}*\\.",
        "fr": "Arrêt à *{stop}*, take profit à *{target}*\\.",
        "ar": "إيقاف عند *{stop}*، جني الأرباح عند *{target}*\\.",
        "ru": "Стоп на *{stop}*, тейк\\-профит на *{target}*\\.",
        "ko": "손절 *{stop}*, 익절 *{target}*\\.",
    },
    "🎯 *Take profit: {pct} of margin \\({usd}\\)*\nThe run also ends once its result, net of fees, reaches *\\+{usd}*\\.": {
        "zh": "🎯 *止盈：保证金的 {pct} \\({usd}\\)*\n扣除手续费后的运行结果达到 *\\+{usd}* 时，本次运行也会结束\\.",
        "fr": "🎯 *Take profit : {pct} de la marge \\({usd}\\)*\nLe run s'arrête aussi quand son résultat, net de frais, atteint *\\+{usd}*\\.",
        "ar": "🎯 *جني الأرباح: {pct} من الهامش \\({usd}\\)*\nينتهي التشغيل أيضًا عندما تبلغ نتيجته بعد الرسوم *\\+{usd}*\\.",
        "ru": "🎯 *Тейк\\-профит: {pct} от маржи \\({usd}\\)*\nЗапуск также завершится, когда его результат за вычетом комиссий достигнет *\\+{usd}*\\.",
        "ko": "🎯 *익절: 마진의 {pct} \\({usd}\\)*\n수수료를 뺀 실행 결과가 *\\+{usd}* 에 도달해도 실행이 종료됩니다\\.",
    },
    "There is no take profit: the run goes on to its volume target\\.": {
        "zh": "未设止盈：运行会持续到达到目标交易量\\.",
        "fr": "Pas de take profit : le run continue jusqu'à son volume cible\\.",
        "ar": "لا يوجد جني أرباح: يستمر التشغيل حتى يبلغ حجمه المستهدف\\.",
        "ru": "Тейк\\-профита нет: запуск идёт до целевого объёма\\.",
        "ko": "익절이 없습니다: 목표 거래량까지 계속 실행됩니다\\.",
    },
    "Order size: *{size}*, raised from your margin so that it can be sold again above the exchange minimum\\. Fees are on this size\\.": {
        "zh": "订单规模：*{size}*，高于你的保证金，以便卖出时仍高于交易所最低额\\. 手续费按此规模计算\\.",
        "fr": "Taille de l'ordre : *{size}*, relevée au\\-dessus de votre marge pour rester vendable au\\-dessus du minimum de l'exchange\\. Les frais portent sur cette taille\\.",
        "ar": "حجم الأمر: *{size}*، رُفع فوق هامشك ليبقى قابلاً للبيع فوق الحد الأدنى للمنصة\\. تُحسب الرسوم على هذا الحجم\\.",
        "ru": "Размер ордера: *{size}*, увеличен относительно вашей маржи, чтобы его можно было продать выше минимума биржи\\. Комиссии считаются от этого размера\\.",
        "ko": "주문 규모: *{size}*, 거래소 최소 금액 이상으로 다시 팔 수 있도록 마진보다 높였습니다\\. 수수료는 이 규모 기준입니다\\.",
    },
    "Target volume: *{target}*": {
        "zh": "目标交易量：*{target}*",
        "fr": "Volume cible : *{target}*",
        "ar": "الحجم المستهدف: *{target}*",
        "ru": "Целевой объём: *{target}*",
        "ko": "목표 거래량: *{target}*",
    },
    # -- the reply to a typed strategy setting (plain text: the formatter escapes it) --
    "Margin": {"zh": "保证金", "fr": "Marge", "ar": "الهامش", "ru": "Маржа", "ko": "마진"},
    "Session margin": {"zh": "会话保证金", "fr": "Marge de session", "ar": "هامش الجلسة", "ru": "Маржа сессии", "ko": "세션 마진"},
    "Size (per leg)": {"zh": "数量（每腿）", "fr": "Taille (par jambe)", "ar": "الحجم (لكل جزء)", "ru": "Размер (на ногу)", "ko": "크기 (레그당)"},
    "Target volume": {"zh": "目标交易量", "fr": "Volume cible", "ar": "الحجم المستهدف", "ru": "Целевой объём", "ko": "목표 거래량"},
    "Session cap": {"zh": "会话上限", "fr": "Plafond de session", "ar": "سقف الجلسة", "ru": "Лимит сессии", "ko": "세션 한도"},
    "Inventory soft limit": {"zh": "库存软上限", "fr": "Limite souple d'inventaire", "ar": "الحد المرن للمخزون", "ru": "Мягкий лимит позиции", "ko": "재고 소프트 한도"},
    "Inventory hard limit": {"zh": "库存硬上限", "fr": "Limite stricte d'inventaire", "ar": "الحد الصارم للمخزون", "ru": "Жёсткий лимит позиции", "ko": "재고 하드 한도"},
    "Expected budget": {"zh": "预期预算", "fr": "Budget prévu", "ar": "الميزانية المتوقعة", "ru": "Ожидаемый бюджет", "ko": "예상 예산"},
    "Minimum spread": {"zh": "最小价差", "fr": "Spread minimum", "ar": "أدنى سبريد", "ru": "Минимальный спред", "ko": "최소 스프레드"},
    "Maximum spread": {"zh": "最大价差", "fr": "Spread maximum", "ar": "أقصى سبريد", "ru": "Максимальный спред", "ko": "최대 스프레드"},
    "Stop distance": {"zh": "止损距离", "fr": "Distance du stop", "ar": "مسافة الوقف", "ru": "Расстояние стопа", "ko": "손절 거리"},
    "Trail distance": {"zh": "追踪距离", "fr": "Distance de suivi", "ar": "مسافة التتبع", "ru": "Расстояние трейлинга", "ko": "추적 거리"},
    "Soft reset": {"zh": "软重置", "fr": "Réinitialisation souple", "ar": "إعادة الضبط المرنة", "ru": "Мягкий сброс", "ko": "소프트 리셋"},
    "Trend drift": {"zh": "趋势漂移", "fr": "Dérive de tendance", "ar": "انحراف الاتجاه", "ru": "Дрейф тренда", "ko": "추세 드리프트"},
    "Switch to RGRID": {"zh": "切换到 RGRID", "fr": "Passage à RGRID", "ar": "التحويل إلى RGRID", "ru": "Переход на RGRID", "ko": "RGRID 전환"},
    "Switch to GRID": {"zh": "切换到 GRID", "fr": "Passage à GRID", "ar": "التحويل إلى GRID", "ru": "Переход на GRID", "ko": "GRID 전환"},
    "Confirm ticks": {"zh": "确认周期数", "fr": "Ticks de confirmation", "ar": "نبضات التأكيد", "ru": "Тиков подтверждения", "ko": "확인 틱"},
    "Levels": {"zh": "层数", "fr": "Niveaux", "ar": "المستويات", "ru": "Уровни", "ko": "레벨"},
    "Run duration": {"zh": "运行时长", "fr": "Durée d'exécution", "ar": "مدة التشغيل", "ru": "Время работы", "ko": "실행 시간"},
    "Fast-move pause": {"zh": "急变暂停", "fr": "Pause sur mouvement rapide", "ar": "الإيقاف المؤقت عند الحركة السريعة", "ru": "Пауза при резком движении", "ko": "급변동 일시정지"},
    "Minimum hold": {"zh": "最短持有", "fr": "Détention minimale", "ar": "أدنى مدة احتفاظ", "ru": "Минимальное удержание", "ko": "최소 보유"},
    "Cycles": {"zh": "周期数", "fr": "Cycles", "ar": "الدورات", "ru": "Циклы", "ko": "사이클"},
    "off": {"zh": "关闭", "fr": "désactivé", "ar": "متوقف", "ru": "выкл.", "ko": "꺼짐"},
    "auto": {"zh": "自动", "fr": "auto", "ar": "تلقائي", "ru": "авто", "ko": "자동"},
    "until stopped": {"zh": "直到手动停止", "fr": "jusqu'à l'arrêt", "ar": "حتى الإيقاف", "ru": "до остановки", "ko": "중지할 때까지"},
    # -- /revoke: stop everything here before 1-Click Trading goes off --
    "Stop everything here first: send /stop\\_all, then cancel open orders and close positions in 📁 Portfolio": {
        "zh": "先在这里停止一切：发送 /stop\\_all，然后在 📁 投资组合 中取消挂单并平仓",
        "fr": "Arrêtez d'abord tout ici : envoyez /stop\\_all, puis annulez les ordres ouverts et fermez les positions dans 📁 Portefeuille",
        "ar": "أوقف كل شيء هنا أولاً: أرسل /stop\\_all، ثم ألغِ الأوامر المفتوحة وأغلق المراكز في 📁 المحفظة",
        "ru": "Сначала остановите всё здесь: отправьте /stop\\_all, затем отмените открытые ордера и закройте позиции в 📁 Портфель",
        "ko": "먼저 여기에서 모두 중지하세요: /stop\\_all 을 보낸 뒤 📁 포트폴리오에서 미체결 주문을 취소하고 포지션을 청산하세요",
    },
    "Open Nado → Settings": {
        "zh": "打开 Nado → 设置",
        "fr": "Ouvrez Nado → Paramètres",
        "ar": "افتح Nado → الإعدادات",
        "ru": "Откройте Nado → Настройки",
        "ko": "Nado → 설정 열기",
    },
    "1\\-Click Trading → Advanced 1CT": {
        "zh": "一键交易 → 高级 1CT",
        "fr": "Trading 1\\-Clic → 1CT avancé",
        "ar": "التداول بنقرة واحدة → 1CT المتقدم",
        "ru": "Торговля в 1 клик → Расширенный 1CT",
        "ko": "원클릭 거래 → 고급 1CT",
    },
    "🛑 Copy Trading Auto-Stopped": {
        "zh": "🛑 跟单已自动停止",
        "fr": "🛑 Copy trading arrêté automatiquement",
        "ar": "🛑 توقف نسخ التداول تلقائياً",
        "ru": "🛑 Копитрейдинг остановлен автоматически",
        "ko": "🛑 카피 트레이딩 자동 중지",
    },
    "🎯 Copy Trading Auto-Stopped — Target Hit!": {
        "zh": "🎯 跟单已自动停止，已达到目标！",
        "fr": "🎯 Copy trading arrêté automatiquement : objectif atteint !",
        "ar": "🎯 توقف نسخ التداول تلقائياً: تم بلوغ الهدف!",
        "ru": "🎯 Копитрейдинг остановлен автоматически: цель достигнута!",
        "ko": "🎯 카피 트레이딩 자동 중지: 목표 달성!",
    },
    "Cumulative loss hit {pct}% (limit: {limit}%)": {
        "zh": "累计亏损达到 {pct}%（上限：{limit}%）",
        "fr": "La perte cumulée a atteint {pct}% (limite : {limit}%)",
        "ar": "بلغت الخسارة التراكمية {pct}% (الحد: {limit}%)",
        "ru": "Суммарный убыток достиг {pct}% (лимит: {limit}%)",
        "ko": "누적 손실 {pct}% 도달 (한도: {limit}%)",
    },
    "Cumulative profit hit {pct}% (target: {limit}%)": {
        "zh": "累计盈利达到 {pct}%（目标：{limit}%）",
        "fr": "Le profit cumulé a atteint {pct}% (objectif : {limit}%)",
        "ar": "بلغ الربح التراكمي {pct}% (الهدف: {limit}%)",
        "ru": "Суммарная прибыль достигла {pct}% (цель: {limit}%)",
        "ko": "누적 수익 {pct}% 도달 (목표: {limit}%)",
    },
    "Net P&L: {net} (realized {realized}, unrealized {unrealized}, fees {fees}, funding {funding}) / {budget} allocated": {
        "zh": "净盈亏：{net}（已实现 {realized}，未实现 {unrealized}，手续费 {fees}，资金费 {funding}）/ 已分配 {budget}",
        "fr": "P&L net : {net} (réalisé {realized}, latent {unrealized}, frais {fees}, funding {funding}) / {budget} alloués",
        "ar": "صافي الربح والخسارة: {net} (محقق {realized}، غير محقق {unrealized}، الرسوم {fees}، التمويل {funding}) / المخصص {budget}",
        "ru": "Чистый P&L: {net} (реализованный {realized}, нереализованный {unrealized}, комиссии {fees}, фандинг {funding}) / выделено {budget}",
        "ko": "순손익: {net} (실현 {realized}, 미실현 {unrealized}, 수수료 {fees}, 펀딩 {funding}) / 배정액 {budget}",
    },
    "Closed {count} copied position(s) for {pnl}.": {
        "zh": "已平仓 {count} 个跟单仓位，盈亏 {pnl}。",
        "fr": "{count} position(s) copiée(s) fermée(s) pour {pnl}.",
        "ar": "تم إغلاق {count} من المراكز المنسوخة بنتيجة {pnl}.",
        "ru": "Закрыто скопированных позиций: {count}, результат {pnl}.",
        "ko": "복사한 포지션 {count}개를 {pnl}에 청산했습니다.",
    },
    "⚠️ Some closes failed and will be retried: {errors}": {
        "zh": "⚠️ 部分平仓失败，将会重试：{errors}",
        "fr": "⚠️ Certaines fermetures ont échoué et seront réessayées : {errors}",
        "ar": "⚠️ فشل إغلاق بعض المراكز وستتم إعادة المحاولة: {errors}",
        "ru": "⚠️ Некоторые позиции закрыть не удалось, попытка повторится: {errors}",
        "ko": "⚠️ 일부 청산에 실패하여 다시 시도합니다: {errors}",
    },
    "⚠️ The price of {products} cannot be read. Until it can, your copy does not take profit and its stop loss may not work. You can stop the copy in My Copies or close the position on Nado.": {
        "zh": "⚠️ 无法读取 {products} 的价格。在恢复之前，您的跟单不会止盈，止损也可能不起作用。您可以在“我的跟单”中停止跟单，或在 Nado 上平仓。",
        "fr": "⚠️ Le prix de {products} est illisible. Tant que c'est le cas, votre copie ne prend pas de profit et son stop loss peut ne pas fonctionner. Vous pouvez arrêter la copie dans Mes copies ou fermer la position sur Nado.",
        "ar": "⚠️ تعذرت قراءة سعر {products}. حتى يعود، لن تجني نسختك الأرباح وقد لا يعمل وقف الخسارة. يمكنك إيقاف النسخ من «نسخي» أو إغلاق المركز على Nado.",
        "ru": "⚠️ Не удаётся прочитать цену {products}. Пока её нет, копия не фиксирует прибыль, а стоп-лосс может не сработать. Вы можете остановить копию в разделе «Мои копии» или закрыть позицию на Nado.",
        "ko": "⚠️ {products} 가격을 읽을 수 없습니다. 복구될 때까지 이 카피는 익절하지 않으며 손절도 작동하지 않을 수 있습니다. 내 카피에서 중지하거나 Nado에서 포지션을 청산할 수 있습니다.",
    },
    "Enter a percentage from {low} to {high}, or 0 to switch it off. Nothing was changed.": {
        "zh": "请输入 {low} 到 {high} 之间的百分比，或输入 0 关闭。未做任何更改。",
        "fr": "Saisissez un pourcentage de {low} à {high}, ou 0 pour le désactiver. Rien n'a été modifié.",
        "ar": "أدخل نسبة مئوية من {low} إلى {high}، أو 0 لإيقافه. لم يتغير شيء.",
        "ru": "Введите процент от {low} до {high} или 0, чтобы отключить. Ничего не изменено.",
        "ko": "{low}에서 {high} 사이의 퍼센트를 입력하거나, 끄려면 0을 입력하세요. 변경된 내용이 없습니다.",
    },
    "This copy has stopped or is closing its positions. Nothing was changed.": {
        "zh": "该跟单已停止或正在平仓。未做任何更改。",
        "fr": "Cette copie est arrêtée ou ferme ses positions. Rien n'a été modifié.",
        "ar": "توقفت هذه النسخة أو أنها تغلق مراكزها. لم يتغير شيء.",
        "ru": "Эта копия остановлена или закрывает позиции. Ничего не изменено.",
        "ko": "이 카피는 중지되었거나 포지션을 청산하는 중입니다. 변경된 내용이 없습니다.",
    },
    "⚠️ This copy has stopped or is closing its positions\\. Nothing was changed\\.": {
        "zh": "⚠️ 该跟单已停止或正在平仓。未做任何更改。",
        "fr": "⚠️ Cette copie est arrêtée ou ferme ses positions\\. Rien n'a été modifié\\.",
        "ar": "⚠️ توقفت هذه النسخة أو أنها تغلق مراكزها\\. لم يتغير شيء\\.",
        "ru": "⚠️ Эта копия остановлена или закрывает позиции\\. Ничего не изменено\\.",
        "ko": "⚠️ 이 카피는 중지되었거나 포지션을 청산하는 중입니다\\. 변경된 내용이 없습니다\\.",
    },
    "The stop loss of this copy is now {value}.": {
        "zh": "该跟单的止损现为 {value}。",
        "fr": "Le stop loss de cette copie est maintenant : {value}.",
        "ar": "وقف الخسارة لهذه النسخة الآن: {value}.",
        "ru": "Стоп-лосс этой копии теперь: {value}.",
        "ko": "이 카피의 손절: {value}.",
    },
    "The take profit of this copy is now {value}.": {
        "zh": "该跟单的止盈现为 {value}。",
        "fr": "Le take profit de cette copie est maintenant : {value}.",
        "ar": "جني الأرباح لهذه النسخة الآن: {value}.",
        "ru": "Тейк-профит этой копии теперь: {value}.",
        "ko": "이 카피의 익절: {value}.",
    },
    "🛡 *Stop loss and take profit*\n\nTrader: *{trader}*\nBudget: *{budget}*\nResult so far: *{net}*\nStop loss: *{sl}*\nTake profit: *{tp}*\n\nBoth are a percentage of the budget of this copy\\. The result is the profit or loss of its open and closed positions, minus fees and funding\\. A new number applies from the next check, in about 30 seconds\\. If the copy is already past it, its positions are closed then\\.": {
        "zh": "🛡 *止损和止盈*\n\n交易员：*{trader}*\n预算：*{budget}*\n目前结果：*{net}*\n止损：*{sl}*\n止盈：*{tp}*\n\n两者都是该跟单预算的百分比。结果是其未平仓和已平仓仓位的盈亏，减去手续费和资金费。新数值从下次检查起生效，大约 30 秒。如果跟单已经超过该数值，届时会平仓。",
        "fr": "🛡 *Stop loss et take profit*\n\nTrader : *{trader}*\nBudget : *{budget}*\nRésultat actuel : *{net}*\nStop loss : *{sl}*\nTake profit : *{tp}*\n\nLes deux sont un pourcentage du budget de cette copie\\. Le résultat est le gain ou la perte de ses positions ouvertes et fermées, moins les frais et le funding\\. Un nouveau chiffre s'applique dès la prochaine vérification, dans environ 30 secondes\\. Si la copie l'a déjà dépassé, ses positions sont alors fermées\\.",
        "ar": "🛡 *وقف الخسارة وجني الأرباح*\n\nالمتداول: *{trader}*\nالميزانية: *{budget}*\nالنتيجة حتى الآن: *{net}*\nوقف الخسارة: *{sl}*\nجني الأرباح: *{tp}*\n\nكلاهما نسبة مئوية من ميزانية هذه النسخة\\. النتيجة هي ربح أو خسارة مراكزها المفتوحة والمغلقة ناقص الرسوم والتمويل\\. يسري الرقم الجديد من الفحص التالي خلال نحو 30 ثانية\\. إذا كانت النسخة قد تجاوزته بالفعل فستُغلق مراكزها عندها\\.",
        "ru": "🛡 *Стоп\\-лосс и тейк\\-профит*\n\nТрейдер: *{trader}*\nБюджет: *{budget}*\nРезультат сейчас: *{net}*\nСтоп\\-лосс: *{sl}*\nТейк\\-профит: *{tp}*\n\nОба задаются в процентах от бюджета этой копии\\. Результат: прибыль или убыток её открытых и закрытых позиций за вычетом комиссий и фандинга\\. Новое значение действует со следующей проверки, примерно через 30 секунд\\. Если копия уже его превысила, её позиции будут закрыты\\.",
        "ko": "🛡 *손절 및 익절*\n\n트레이더: *{trader}*\n예산: *{budget}*\n현재 결과: *{net}*\n손절: *{sl}*\n익절: *{tp}*\n\n둘 다 이 카피 예산의 퍼센트입니다\\. 결과는 열린 포지션과 닫힌 포지션의 손익에서 수수료와 펀딩을 뺀 값입니다\\. 새 값은 약 30초 뒤 다음 확인부터 적용됩니다\\. 카피가 이미 그 값을 넘었다면 그때 포지션이 청산됩니다\\.",
    },
    "⏸ This copy is paused: neither of them is checked until you resume it\\.": {
        "zh": "⏸ 该跟单已暂停：在您恢复之前，两者都不会检查。",
        "fr": "⏸ Cette copie est en pause : aucun des deux n'est vérifié tant que vous ne la reprenez pas\\.",
        "ar": "⏸ هذه النسخة متوقفة مؤقتاً: لن يُفحص أي منهما حتى تستأنفها\\.",
        "ru": "⏸ Эта копия на паузе: ни то ни другое не проверяется, пока вы её не возобновите\\.",
        "ko": "⏸ 이 카피는 일시중지 상태입니다: 재개할 때까지 둘 다 확인되지 않습니다\\.",
    },
    "✏️ Send the stop loss for *{trader}* in % of its {budget} budget, for example `7\\.5`\\. Send `0` to switch it off\\.\n\nNow: *{now}*": {
        "zh": "✏️ 请发送 *{trader}* 的止损，以其 {budget} 预算的百分比表示，例如 `7\\.5`。发送 `0` 可关闭。\n\n当前：*{now}*",
        "fr": "✏️ Envoyez le stop loss pour *{trader}* en % de son budget de {budget}, par exemple `7\\.5`\\. Envoyez `0` pour le désactiver\\.\n\nActuel : *{now}*",
        "ar": "✏️ أرسل وقف الخسارة لـ *{trader}* كنسبة % من ميزانيته {budget}، مثلاً `7\\.5`\\. أرسل `0` لإيقافه\\.\n\nالآن: *{now}*",
        "ru": "✏️ Отправьте стоп\\-лосс для *{trader}* в % от бюджета {budget}, например `7\\.5`\\. Отправьте `0`, чтобы отключить\\.\n\nСейчас: *{now}*",
        "ko": "✏️ *{trader}* 의 손절을 예산 {budget} 의 %로 보내세요\\. 예: `7\\.5`\\. 끄려면 `0`을 보내세요\\.\n\n현재: *{now}*",
    },
    "✏️ Send the take profit for *{trader}* in % of its {budget} budget, for example `50`\\. Send `0` to switch it off\\.\n\nNow: *{now}*": {
        "zh": "✏️ 请发送 *{trader}* 的止盈，以其 {budget} 预算的百分比表示，例如 `50`。发送 `0` 可关闭。\n\n当前：*{now}*",
        "fr": "✏️ Envoyez le take profit pour *{trader}* en % de son budget de {budget}, par exemple `50`\\. Envoyez `0` pour le désactiver\\.\n\nActuel : *{now}*",
        "ar": "✏️ أرسل جني الأرباح لـ *{trader}* كنسبة % من ميزانيته {budget}، مثلاً `50`\\. أرسل `0` لإيقافه\\.\n\nالآن: *{now}*",
        "ru": "✏️ Отправьте тейк\\-профит для *{trader}* в % от бюджета {budget}, например `50`\\. Отправьте `0`, чтобы отключить\\.\n\nСейчас: *{now}*",
        "ko": "✏️ *{trader}* 의 익절을 예산 {budget} 의 %로 보내세요\\. 예: `50`\\. 끄려면 `0`을 보내세요\\.\n\n현재: *{now}*",
    },
    "You already copy this trader and the copy is paused. Tap Resume in My Copies to go on, or SL / TP to change its stop loss or take profit. For other settings, stop it first and start again. Nothing was changed.": {
        "zh": "您已在跟单该交易员，且跟单已暂停。请在“我的跟单”中点击恢复以继续，或点击止损 / 止盈来修改止损或止盈。如需更改其他设置，请先停止再重新开始。未做任何更改。",
        "fr": "Vous copiez déjà ce trader et la copie est en pause. Dans Mes copies, touchez Reprendre pour continuer, ou SL / TP pour changer son stop loss ou son take profit. Pour les autres réglages, arrêtez-la puis recommencez. Rien n'a été modifié.",
        "ar": "أنت تنسخ هذا المتداول بالفعل والنسخة متوقفة مؤقتاً. اضغط استئناف في «نسخي» للمتابعة، أو SL / TP لتغيير وقف الخسارة أو جني الأرباح. للإعدادات الأخرى أوقفها أولاً ثم ابدأ من جديد. لم يتغير شيء.",
        "ru": "Вы уже копируете этого трейдера, и копия на паузе. В разделе «Мои копии» нажмите «Возобновить», чтобы продолжить, или СЛ / ТП, чтобы изменить стоп-лосс или тейк-профит. Для других настроек сначала остановите копию и запустите заново. Ничего не изменено.",
        "ko": "이미 이 트레이더를 카피 중이며 카피가 일시중지되었습니다. 내 카피에서 재개를 눌러 계속하거나 손절 / 익절을 눌러 값을 변경하세요. 다른 설정은 먼저 중지한 뒤 다시 시작하세요. 변경된 내용이 없습니다.",
    },
    "You already copy this trader. Tap SL / TP in My Copies to change its stop loss or take profit. For other settings, stop it first and start again. Nothing was changed.": {
        "zh": "您已在跟单该交易员。请在“我的跟单”中点击止损 / 止盈来修改止损或止盈。如需更改其他设置，请先停止再重新开始。未做任何更改。",
        "fr": "Vous copiez déjà ce trader. Dans Mes copies, touchez SL / TP pour changer son stop loss ou son take profit. Pour les autres réglages, arrêtez la copie puis recommencez. Rien n'a été modifié.",
        "ar": "أنت تنسخ هذا المتداول بالفعل. اضغط SL / TP في «نسخي» لتغيير وقف الخسارة أو جني الأرباح. للإعدادات الأخرى أوقف النسخة أولاً ثم ابدأ من جديد. لم يتغير شيء.",
        "ru": "Вы уже копируете этого трейдера. В разделе «Мои копии» нажмите СЛ / ТП, чтобы изменить стоп-лосс или тейк-профит. Для других настроек сначала остановите копию и запустите заново. Ничего не изменено.",
        "ko": "이미 이 트레이더를 카피 중입니다. 내 카피에서 손절 / 익절을 눌러 값을 변경하세요. 다른 설정은 먼저 중지한 뒤 다시 시작하세요. 변경된 내용이 없습니다.",
    },
}


def _translate_lookup(source: dict[str, dict[str, str]], text: str, lang: str) -> str:
    if lang == "en":
        return text
    has_check = text.endswith(" ✅")
    base = text[:-2] if has_check else text
    entry = source.get(base)
    if entry is not None and lang in entry:
        translated = entry[lang]
    else:
        translated = _resolve_missing(base, lang)
    return f"{translated} ✅" if has_check else translated


def localize_label(text: str, lang: str | None = None) -> str:
    return _translate_lookup(_LABELS, text, normalize_lang(lang))


def localize_text(text: str, lang: str | None = None) -> str:
    selected = normalize_lang(lang if lang is not None else get_active_language())
    if selected == "en" or not text:
        return text
    return _translate_lookup(_TEXTS, text, selected)


def _button_extras(btn) -> dict:
    """The parts of a button a translation must not drop: its colour and anything else
    sent past the library. PTB 22.6 has no ``style`` field, so ours travel in
    ``api_kwargs``; newer releases have the field itself."""
    extras = {
        name: value for name in ("style", "icon_custom_emoji_id")
        if (value := getattr(btn, name, None)) is not None
    }
    if passed := dict(getattr(btn, "api_kwargs", None) or {}):
        extras["api_kwargs"] = passed
    return extras


def localize_markup(markup, lang: str | None = None):
    selected = normalize_lang(lang)
    if selected == "en" or markup is None:
        return markup
    if isinstance(markup, InlineKeyboardMarkup):
        rows = []
        for row in markup.inline_keyboard:
            new_row = []
            for btn in row:
                new_row.append(
                    InlineKeyboardButton(
                        text=localize_label(btn.text, selected),
                        callback_data=btn.callback_data,
                        url=btn.url,
                        switch_inline_query=btn.switch_inline_query,
                        switch_inline_query_current_chat=btn.switch_inline_query_current_chat,
                        callback_game=btn.callback_game,
                        pay=btn.pay,
                        login_url=btn.login_url,
                        web_app=btn.web_app,
                        switch_inline_query_chosen_chat=btn.switch_inline_query_chosen_chat,
                        copy_text=btn.copy_text,
                        **_button_extras(btn),
                    )
                )
            rows.append(new_row)
        return InlineKeyboardMarkup(rows)
    if isinstance(markup, ReplyKeyboardMarkup):
        rows = []
        for row in markup.keyboard:
            rows.append([
                KeyboardButton(localize_label(btn.text, selected), **_button_extras(btn)) for btn in row
            ])
        return ReplyKeyboardMarkup(
            rows,
            resize_keyboard=markup.resize_keyboard,
            one_time_keyboard=markup.one_time_keyboard,
            selective=markup.selective,
            input_field_placeholder=markup.input_field_placeholder,
            is_persistent=markup.is_persistent,
        )
    return markup


def localize_payload(text: str | None = None, reply_markup=None, lang: str | None = None):
    selected = normalize_lang(lang if lang is not None else get_active_language())
    localized_text = localize_text(text, selected) if text is not None else text
    localized_markup = localize_markup(reply_markup, selected) if reply_markup is not None else reply_markup
    return localized_text, localized_markup


def _build_reverse_label_map() -> dict[str, tuple[str, ...]]:
    """translated label -> ALL English siblings that produce it.

    Some locales translate two distinct English labels identically (ko renders
    both "⚙️ Settings" and "⚙️ Configure" as "⚙️ 설정"). Keeping every sibling
    lets the caller disambiguate; a single-winner map silently misroutes the
    losing sibling (that exact failure shipped for ko Settings and ru Back).
    """
    reverse: dict[str, tuple[str, ...]] = {}
    for en_label, translations in _LABELS.items():
        for _lang_code, translated in translations.items():
            if translated != en_label:
                siblings = reverse.get(translated, ())
                if en_label not in siblings:
                    reverse[translated] = siblings + (en_label,)
    return reverse


_REVERSE_LABEL_MAP = _build_reverse_label_map()


def resolve_reply_button_text(text: str, prefer=None) -> str:
    """Map a (possibly translated) reply-button label back to English.

    ``prefer`` is an optional ``str -> bool`` predicate for picking among
    colliding English siblings — reply routing passes
    ``REPLY_BUTTON_MAP.__contains__`` so the routable sibling always wins
    (i18n cannot import handlers, hence injection). Falls back to the first
    sibling, then to the text itself.
    """
    siblings = _REVERSE_LABEL_MAP.get(text)
    if not siblings:
        return text
    if prefer is not None:
        for sibling in siblings:
            if prefer(sibling):
                return sibling
    return siblings[0]

