"""Words of the market maker screens."""

WORDS: dict[str, dict[str, str]] = {
    # ── the start card ──
    "**{orders} in orders, stop loss {loss}**": {
        "zh": "**挂单 {orders}，止损 {loss}**", "fr": "**{orders} d'ordres, stop loss {loss}**",
        "ar": "**أوامر بقيمة {orders}، وقف الخسارة {loss}**", "ru": "**Ордера на {orders}, стоп-лосс {loss}**",
        "ko": "**주문 {orders}, 손절 {loss}**"},
    "**{orders} in orders each way, stop loss {loss}**": {
        "zh": "**买卖各挂单 {orders}，止损 {loss}**", "fr": "**{orders} d'ordres de chaque côté, stop loss {loss}**",
        "ar": "**أوامر بقيمة {orders} في كل اتجاه، وقف الخسارة {loss}**",
        "ru": "**Ордера на {orders} в каждую сторону, стоп-лосс {loss}**", "ko": "**매수·매도 각각 주문 {orders}, 손절 {loss}**"},
    "**{orders} in orders, stops at about {loss}**": {
        "zh": "**挂单 {orders}，约 {loss} 时停止**", "fr": "**{orders} d'ordres, arrêt vers {loss}**",
        "ar": "**أوامر بقيمة {orders}، يتوقف عند نحو {loss}**", "ru": "**Ордера на {orders}, остановка около {loss}**",
        "ko": "**주문 {orders}, 약 {loss}에서 중지**"},
    "**{orders} in orders each way, stops at about {loss}**": {
        "zh": "**买卖各挂单 {orders}，约 {loss} 时停止**", "fr": "**{orders} d'ordres de chaque côté, arrêt vers {loss}**",
        "ar": "**أوامر بقيمة {orders} في كل اتجاه، يتوقف عند نحو {loss}**",
        "ru": "**Ордера на {orders} в каждую сторону, остановка около {loss}**",
        "ko": "**매수·매도 각각 주문 {orders}, 약 {loss}에서 중지**"},
    "**{orders} in orders, no stop loss**": {
        "zh": "**挂单 {orders}，没有止损**", "fr": "**{orders} d'ordres, sans stop loss**",
        "ar": "**أوامر بقيمة {orders}، بلا وقف خسارة**", "ru": "**Ордера на {orders}, без стоп-лосса**",
        "ko": "**주문 {orders}, 손절 없음**"},
    "**{orders} in orders each way, no stop loss**": {
        "zh": "**买卖各挂单 {orders}，没有止损**", "fr": "**{orders} d'ordres de chaque côté, sans stop loss**",
        "ar": "**أوامر بقيمة {orders} في كل اتجاه، بلا وقف خسارة**",
        "ru": "**Ордера на {orders} в каждую сторону, без стоп-лосса**", "ko": "**매수·매도 각각 주문 {orders}, 손절 없음**"},
    "**The figures for {coin} are loading**": {
        "zh": "**{coin} 的数据加载中**", "fr": "**Les chiffres de {coin} se chargent**",
        "ar": "**جارٍ تحميل أرقام {coin}**", "ru": "**Данные по {coin} загружаются**", "ko": "**{coin} 수치를 불러오는 중**"},
    "Market Maker · {mode} · {network}": {
        "zh": "Market Maker · {mode} · {network}", "fr": "Market Maker · {mode} · {network}",
        "ar": "Market Maker · {mode} · {network}", "ru": "Market Maker · {mode} · {network}",
        "ko": "Market Maker · {mode} · {network}"},
    "Market Maker · {coin} {mode}": {
        "zh": "Market Maker · {coin} {mode}", "fr": "Market Maker · {coin} {mode}", "ar": "Market Maker · {coin} {mode}",
        "ru": "Market Maker · {coin} {mode}", "ko": "Market Maker · {coin} {mode}"},
    "Buys below the price and sells above it. Grid suits a price that moves sideways. It loses when the price runs one way.": {
        "zh": "在价格下方买入，在上方卖出。Grid 适合横盘行情。价格单边走时会亏损。",
        "fr": "Achète sous le prix et vend au-dessus. Grid convient à un prix qui évolue à plat. Il perd quand le prix part dans un seul sens.",
        "ar": "يشتري تحت السعر ويبيع فوقه. يناسب Grid السعر الذي يتحرك عرضيًا، ويخسر عندما يندفع السعر في اتجاه واحد.",
        "ru": "Покупает ниже цены и продаёт выше. Grid подходит, когда цена стоит в боковике. Он теряет, когда цена идёт в одну сторону.",
        "ko": "가격 아래에서 사고 위에서 팝니다. Grid는 횡보장에 맞습니다. 가격이 한 방향으로 달리면 손실이 납니다."},
    "Buys just below the price and sells just above it, over and over. Mid earns a small gap while the price hardly moves. It loses when the price runs one way, or when the gap does not cover the fees.": {
        "zh": "紧贴价格下方买入、上方卖出，不断重复。价格几乎不动时，Mid 赚取很小的价差。价格单边走，或价差不够付手续费时，会亏损。",
        "fr": "Achète juste sous le prix et vend juste au-dessus, encore et encore. Mid gagne un petit écart tant que le prix bouge à peine. Il perd quand le prix part dans un seul sens, ou quand l'écart ne couvre pas les frais.",
        "ar": "يشتري تحت السعر مباشرة ويبيع فوقه مباشرة، مرة بعد مرة. يكسب Mid فارقًا صغيرًا ما دام السعر شبه ثابت، ويخسر عندما يندفع السعر في اتجاه واحد أو عندما لا يغطي الفارق الرسوم.",
        "ru": "Снова и снова покупает чуть ниже цены и продаёт чуть выше. Mid зарабатывает небольшую разницу, пока цена почти стоит. Он теряет, когда цена идёт в одну сторону или разница не покрывает комиссии.",
        "ko": "가격 바로 아래에서 사고 바로 위에서 파는 일을 반복합니다. 가격이 거의 움직이지 않을 때 Mid는 작은 차익을 얻습니다. 가격이 한 방향으로 달리거나 차익이 수수료보다 작으면 손실이 납니다."},
    "Buys when the price breaks up, sells when it breaks down, and adds while the move goes on. Reverse Grid earns on a long move one way. It loses when the price turns back.": {
        "zh": "价格向上突破时买入，向下突破时卖出，行情延续时加仓。Reverse Grid 在长单边行情中赚钱。价格掉头时会亏损。",
        "fr": "Achète quand le prix casse à la hausse, vend quand il casse à la baisse, et renforce tant que le mouvement dure. Reverse Grid gagne sur un long mouvement dans un seul sens. Il perd quand le prix se retourne.",
        "ar": "يشتري عندما يخترق السعر صعودًا، ويبيع عندما يكسر هبوطًا، ويزيد المركز ما دامت الحركة مستمرة. يكسب Reverse Grid من حركة طويلة في اتجاه واحد، ويخسر عندما يرتد السعر.",
        "ru": "Покупает при пробое вверх, продаёт при пробое вниз и добавляет, пока движение идёт. Reverse Grid зарабатывает на длинном движении в одну сторону. Он теряет, когда цена разворачивается.",
        "ko": "가격이 위로 뚫리면 사고 아래로 뚫리면 팔며, 움직임이 이어지는 동안 물량을 더합니다. Reverse Grid는 한 방향으로 길게 움직일 때 수익을 냅니다. 가격이 되돌아오면 손실이 납니다."},
    "Runs Grid while the price moves sideways and Reverse Grid while it runs one way. Dynamic Grid earns when it switches in time. It loses when the price keeps changing, because each switch closes the position and costs fees.": {
        "zh": "横盘时运行 Grid，单边行情时运行 Reverse Grid。切换及时，Dynamic Grid 就能赚钱。行情来回变化时会亏损，因为每次切换都要平仓并付手续费。",
        "fr": "Utilise Grid quand le prix évolue à plat et Reverse Grid quand il part dans un seul sens. Dynamic Grid gagne quand il change à temps. Il perd quand le prix hésite sans cesse, car chaque changement ferme la position et coûte des frais.",
        "ar": "يشغّل Grid عندما يتحرك السعر عرضيًا وReverse Grid عندما يندفع في اتجاه واحد. يكسب Dynamic Grid عندما يبدّل في الوقت المناسب، ويخسر عندما يتقلب السعر باستمرار، لأن كل تبديل يغلق المركز ويكلّف رسومًا.",
        "ru": "В боковике работает как Grid, при движении в одну сторону как Reverse Grid. Dynamic Grid зарабатывает, когда переключается вовремя. Он теряет, когда рынок постоянно меняется: каждое переключение закрывает позицию и стоит комиссий.",
        "ko": "횡보할 때는 Grid로, 한 방향으로 달릴 때는 Reverse Grid로 움직입니다. Dynamic Grid는 제때 전환하면 수익을 냅니다. 흐름이 자주 바뀌면 손실이 납니다. 전환할 때마다 포지션을 닫고 수수료를 내기 때문입니다."},
    "On {coin} Dynamic Grid runs only as Grid, because Nado takes no trigger orders there. It loses when the price runs one way.": {
        "zh": "在 {coin} 上，Dynamic Grid 只按 Grid 运行，因为 Nado 在该市场不接受触发单。价格单边走时会亏损。",
        "fr": "Sur {coin}, Dynamic Grid fonctionne seulement comme Grid, car Nado n'y accepte pas d'ordres à déclenchement. Il perd quand le prix part dans un seul sens.",
        "ar": "على {coin} يعمل Dynamic Grid مثل Grid فقط، لأن Nado لا يقبل أوامر التفعيل هناك. ويخسر عندما يندفع السعر في اتجاه واحد.",
        "ru": "На {coin} Dynamic Grid работает только как Grid: Nado не принимает там триггерные ордера. Он теряет, когда цена идёт в одну сторону.",
        "ko": "{coin}에서는 Nado가 트리거 주문을 받지 않아 Dynamic Grid가 Grid로만 작동합니다. 가격이 한 방향으로 달리면 손실이 납니다."},
    "Needs  **{needs}** free: {margin} margin, {aside} kept aside": {
        "zh": "需要可用资金  **{needs}**：保证金 {margin}，预留 {aside}",
        "fr": "Il faut  **{needs}** disponibles : {margin} de marge, {aside} en réserve",
        "ar": "المطلوب  **{needs}** متاحة: هامش {margin} واحتياطي {aside}",
        "ru": "Нужно свободно  **{needs}**: {margin} маржа, {aside} в запасе",
        "ko": "필요  사용 가능 금액 **{needs}**: 증거금 {margin}, 예비금 {aside}"},
    "Needs  **{needs}**": {
        "zh": "需要  **{needs}**", "fr": "Il faut  **{needs}**", "ar": "المطلوب  **{needs}**", "ru": "Нужно  **{needs}**",
        "ko": "필요  **{needs}**"},
    "Your stop loss limits the order size. More leverage does not raise it": {
        "zh": "止损限制了挂单规模，提高杠杆也不会变大",
        "fr": "Votre stop loss limite la taille des ordres. Plus de levier ne l'augmente pas",
        "ar": "وقف الخسارة يحدّ من حجم الأوامر، وزيادة الرافعة لا ترفعه",
        "ru": "Стоп-лосс ограничивает размер ордеров. Большее плечо его не увеличит",
        "ko": "손절이 주문 크기를 제한합니다. 레버리지를 높여도 커지지 않습니다"},
    "{coin} {price} · updated {time}": {
        "zh": "{coin} {price} · 更新于 {time}", "fr": "{coin} {price} · mis à jour à {time}",
        "ar": "{coin} {price} · آخر تحديث {time}", "ru": "{coin} {price} · обновлено в {time}",
        "ko": "{coin} {price} · {time} 업데이트"},
    "Mode: {value}": {"zh": "模式：{value}", "fr": "Mode : {value}", "ar": "الوضع: \u200e{value}", "ru": "Режим: {value}", "ko": "모드: {value}"},
    "Advanced": {"zh": "高级", "fr": "Avancé", "ar": "متقدم", "ru": "Дополнительно", "ko": "고급"},
    # ── stop loss and safety limit ──
    "Stop loss  **off**. Nothing stops the bot at a loss": {
        "zh": "止损  **关闭**。亏损时不会自动停止", "fr": "Stop loss  **désactivé**. Rien n'arrête le bot en cas de perte",
        "ar": "وقف الخسارة  **متوقف**. لا شيء يوقف البوت عند الخسارة",
        "ru": "Стоп-лосс  **выключен**. При убытке бота ничто не остановит",
        "ko": "손절  **꺼짐**. 손실이 나도 봇이 멈추지 않습니다"},
    "Stop loss  **off**. The safety limit stops the bot at about {limit}": {
        "zh": "止损  **关闭**。安全上限会在约 {limit} 时停止机器人",
        "fr": "Stop loss  **désactivé**. La limite de sécurité arrête le bot vers {limit}",
        "ar": "وقف الخسارة  **متوقف**. حد الأمان يوقف البوت عند نحو {limit}",
        "ru": "Стоп-лосс  **выключен**. Защитный лимит остановит бота около {limit}",
        "ko": "손절  **꺼짐**. 안전 한도가 약 {limit}에서 봇을 중지합니다"},
    "Stop loss at {percent}  **{loss}**": {
        "zh": "止损 {percent}  **{loss}**", "fr": "Stop loss à {percent}  **{loss}**", "ar": "وقف الخسارة عند {percent}  **{loss}**",
        "ru": "Стоп-лосс {percent}  **{loss}**", "ko": "손절 {percent}  **{loss}**"},
    "Stop loss  **{loss}** after fees": {
        "zh": "止损  扣除手续费后 **{loss}**", "fr": "Stop loss  **{loss}** après frais", "ar": "وقف الخسارة  **{loss}** بعد الرسوم",
        "ru": "Стоп-лосс  **{loss}** после комиссий", "ko": "손절  수수료 차감 후 **{loss}**"},
    "Stop loss  **{loss}** now": {
        "zh": "当前止损  **{loss}**", "fr": "Stop loss actuel  **{loss}**", "ar": "وقف الخسارة الآن  **{loss}**",
        "ru": "Стоп-лосс сейчас  **{loss}**", "ko": "현재 손절  **{loss}**"},
    "Stop loss  **{loss}**, the same at any leverage": {
        "zh": "止损  **{loss}**，任何杠杆下都一样", "fr": "Stop loss  **{loss}**, le même quel que soit le levier",
        "ar": "وقف الخسارة  **{loss}**، وهو نفسه عند أي رافعة", "ru": "Стоп-лосс  **{loss}**, одинаковый при любом плече",
        "ko": "손절  **{loss}**, 레버리지와 관계없이 같습니다"},
    "**At what loss should the bot stop?**": {
        "zh": "**亏损多少时停止机器人？**", "fr": "**À quelle perte le bot doit-il s'arrêter ?**",
        "ar": "**عند أي خسارة يتوقف البوت؟**", "ru": "**При каком убытке остановить бота?**", "ko": "**손실이 얼마일 때 봇을 멈출까요?**"},
    "Stop loss · Market Maker · {network}": {
        "zh": "止损 · Market Maker · {network}", "fr": "Stop loss · Market Maker · {network}",
        "ar": "وقف الخسارة · Market Maker · {network}", "ru": "Стоп-лосс · Market Maker · {network}",
        "ko": "손절 · Market Maker · {network}"},
    "At {percent} of your {margin} margin  **{loss}** after fees": {
        "zh": "{margin} 保证金的 {percent}  扣除手续费后 **{loss}**", "fr": "À {percent} de vos {margin} de marge  **{loss}** après frais",
        "ar": "عند {percent} من هامشك {margin}  **{loss}** بعد الرسوم", "ru": "{percent} от вашей маржи {margin}  **{loss}** после комиссий",
        "ko": "증거금 {margin}의 {percent}  수수료 차감 후 **{loss}**"},
    "At the stop loss it cancels its orders and closes at the market price. In a fast market you can lose more.": {
        "zh": "到达止损时，它会撤销挂单并按市价平仓。行情剧烈时，亏损可能更大。",
        "fr": "Au stop loss, il annule ses ordres et ferme au prix du marché. Si le marché va vite, vous pouvez perdre plus.",
        "ar": "عند وقف الخسارة يلغي أوامره ويغلق بسعر السوق. في سوق سريع قد تخسر أكثر.",
        "ru": "На стоп-лоссе он отменяет ордера и закрывает позицию по рыночной цене. На быстром рынке убыток может быть больше.",
        "ko": "손절에 닿으면 주문을 취소하고 시장가로 닫습니다. 시장이 급변하면 손실이 더 커질 수 있습니다."},
    "The safety limit applies while your stop loss is off. At a loss of {percent} of your margin it cancels the orders and closes the position. In a fast market you can lose more.": {
        "zh": "止损关闭时，安全上限会生效。亏损达到保证金的 {percent} 时，它会撤销挂单并平仓。行情剧烈时，亏损可能更大。",
        "fr": "La limite de sécurité s'applique tant que votre stop loss est désactivé. À une perte de {percent} de votre marge, elle annule les ordres et ferme la position. Si le marché va vite, vous pouvez perdre plus.",
        "ar": "يعمل حد الأمان ما دام وقف الخسارة متوقفًا. عند خسارة {percent} من هامشك يلغي الأوامر ويغلق المركز. في سوق سريع قد تخسر أكثر.",
        "ru": "Защитный лимит действует, пока стоп-лосс выключен. При убытке {percent} от маржи он отменяет ордера и закрывает позицию. На быстром рынке убыток может быть больше.",
        "ko": "손절이 꺼져 있는 동안에는 안전 한도가 적용됩니다. 손실이 증거금의 {percent}에 이르면 주문을 취소하고 포지션을 닫습니다. 시장이 급변하면 손실이 더 커질 수 있습니다."},
    "Without a stop loss you can lose more than your {margin} margin.": {
        "zh": "没有止损，亏损可能超过你的 {margin} 保证金。", "fr": "Sans stop loss, vous pouvez perdre plus que vos {margin} de marge.",
        "ar": "بلا وقف خسارة قد تخسر أكثر من هامشك {margin}.", "ru": "Без стоп-лосса можно потерять больше вашей маржи {margin}.",
        "ko": "손절이 없으면 증거금 {margin}보다 더 잃을 수 있습니다."},
    "Turn stop loss off": {
        "zh": "关闭止损", "fr": "Désactiver le stop loss", "ar": "إيقاف وقف الخسارة", "ru": "Выключить стоп-лосс", "ko": "손절 끄기"},
    "Tap one, or type a percent from {low} to {high}.": {
        "zh": "点选一个，或输入 {low} 到 {high} 的百分比。", "fr": "Touchez un choix, ou tapez un pourcentage de {low} à {high}.",
        "ar": "اختر قيمة أو اكتب نسبة من {low} إلى {high}.", "ru": "Выберите вариант или введите процент от {low} до {high}.",
        "ko": "하나를 누르거나 {low}에서 {high} 사이의 퍼센트를 입력하세요."},
    "Tap one, or type a percent.": {
        "zh": "点选一个，或输入百分比。", "fr": "Touchez un choix, ou tapez un pourcentage.", "ar": "اختر قيمة أو اكتب نسبة مئوية.",
        "ru": "Выберите вариант или введите процент.", "ko": "하나를 누르거나 퍼센트를 입력하세요."},
    # ── market ──
    "**Which coin should the bot trade?**": {
        "zh": "**机器人交易哪个币？**", "fr": "**Quelle crypto le bot doit-il trader ?**", "ar": "**أي عملة يتداولها البوت؟**",
        "ru": "**Какой монетой торговать боту?**", "ko": "**봇이 어떤 코인을 거래할까요?**"},
    "Market · Market Maker · {network}": {
        "zh": "市场 · Market Maker · {network}", "fr": "Marché · Market Maker · {network}", "ar": "السوق · Market Maker · {network}",
        "ru": "Рынок · Market Maker · {network}", "ko": "마켓 · Market Maker · {network}"},
    "The list of coins is loading.": {
        "zh": "币种列表加载中。", "fr": "La liste des cryptos se charge.", "ar": "جارٍ تحميل قائمة العملات.",
        "ru": "Список монет загружается.", "ko": "코인 목록을 불러오는 중입니다."},
    "Nado lists no markets right now.": {
        "zh": "Nado 目前没有可用市场。", "fr": "Nado ne propose aucun marché pour le moment.", "ar": "لا يعرض Nado أي سوق الآن.",
        "ru": "Сейчас на Nado нет доступных рынков.", "ko": "지금 Nado에 열린 마켓이 없습니다."},
    "Chosen now  **{coin}**": {
        "zh": "当前选择  **{coin}**", "fr": "Choix actuel  **{coin}**", "ar": "المختار الآن  **{coin}**", "ru": "Сейчас выбрано  **{coin}**",
        "ko": "현재 선택  **{coin}**"},
    "Page {page} of {pages}": {
        "zh": "第 {page} 页，共 {pages} 页", "fr": "Page {page} sur {pages}", "ar": "الصفحة {page} من {pages}",
        "ru": "Страница {page} из {pages}", "ko": "{page} / {pages} 페이지"},
    "Tap a coin, or type its name. If your leverage is above its limit, the limit is used.": {
        "zh": "点选币种，或输入名称。如果你的杠杆超过该币上限，将按上限执行。",
        "fr": "Touchez une crypto, ou tapez son nom. Si votre levier dépasse sa limite, c'est la limite qui s'applique.",
        "ar": "اختر عملة أو اكتب اسمها. إذا تجاوزت رافعتك حدّها، يُستخدم الحد.",
        "ru": "Выберите монету или введите её название. Если ваше плечо выше её предела, применится предел.",
        "ko": "코인을 누르거나 이름을 입력하세요. 레버리지가 그 코인의 한도보다 높으면 한도가 적용됩니다."},
    "Previous coins": {"zh": "上一页币种", "fr": "Précédentes", "ar": "العملات السابقة", "ru": "Предыдущие", "ko": "이전 코인"},
    "More coins": {"zh": "更多币种", "fr": "Suivantes", "ar": "عملات أخرى", "ru": "Ещё монеты", "ko": "코인 더 보기"},
    # ── mode ──
    "**What is {coin} doing?**": {
        "zh": "**{coin} 现在怎么走？**", "fr": "**Que fait {coin} ?**", "ar": "**كيف يتحرك {coin} الآن؟**", "ru": "**Что делает {coin}?**",
        "ko": "**{coin}은(는) 어떻게 움직이나요?**"},
    "Mode · Market Maker · {network}": {
        "zh": "模式 · Market Maker · {network}", "fr": "Mode · Market Maker · {network}", "ar": "الوضع · Market Maker · {network}",
        "ru": "Режим · Market Maker · {network}", "ko": "모드 · Market Maker · {network}"},
    "**Grid**  moving sideways": {
        "zh": "**Grid**  横盘", "fr": "**Grid**  évolue à plat", "ar": "**\u2068Grid\u2069**  يتحرك عرضيًا", "ru": "**Grid**  идёт в боковике",
        "ko": "**Grid**  횡보 중"},
    "**Mid**  hardly moving. Trades the most": {
        "zh": "**Mid**  几乎不动。成交最多", "fr": "**Mid**  bouge à peine. Trade le plus", "ar": "**\u2068Mid\u2069**  شبه ثابت. الأكثر تداولًا",
        "ru": "**Mid**  почти стоит. Больше всего сделок", "ko": "**Mid**  거의 움직이지 않음. 거래가 가장 많음"},
    "**Reverse Grid**  running one way. Sets its first orders at once": {
        "zh": "**Reverse Grid**  单边行情。立即挂出首批订单",
        "fr": "**Reverse Grid**  part dans un seul sens. Place ses premiers ordres tout de suite",
        "ar": "**\u2068Reverse Grid\u2069**  يندفع في اتجاه واحد. يضع أوامره الأولى فورًا",
        "ru": "**Reverse Grid**  идёт в одну сторону. Первые ордера ставит сразу",
        "ko": "**Reverse Grid**  한 방향으로 달리는 중. 첫 주문을 바로 넣음"},
    "**Dynamic Grid**  not sure. Switches between the two grids": {
        "zh": "**Dynamic Grid**  不确定。在两种 Grid 之间切换", "fr": "**Dynamic Grid**  pas sûr. Passe d'un Grid à l'autre",
        "ar": "**\u2068Dynamic Grid\u2069**  لست متأكدًا. يبدّل بين الشبكتين", "ru": "**Dynamic Grid**  не уверены. Переключается между двумя сетками",
        "ko": "**Dynamic Grid**  잘 모르겠음. 두 그리드를 오감"},
    "**Reverse Grid**  cannot run on {coin}. Nado takes no trigger orders there": {
        "zh": "**Reverse Grid**  无法在 {coin} 上运行。Nado 在该市场不接受触发单",
        "fr": "**Reverse Grid**  impossible sur {coin}. Nado n'y accepte pas d'ordres à déclenchement",
        "ar": "**\u2068Reverse Grid\u2069**  لا يعمل على {coin}. لا يقبل Nado أوامر التفعيل هناك",
        "ru": "**Reverse Grid**  не работает на {coin}. Nado не принимает там триггерные ордера",
        "ko": "**Reverse Grid**  {coin}에서 실행할 수 없음. Nado가 트리거 주문을 받지 않음"},
    "**Dynamic Grid**  runs only as Grid on {coin}": {
        "zh": "**Dynamic Grid**  在 {coin} 上只按 Grid 运行", "fr": "**Dynamic Grid**  fonctionne seulement comme Grid sur {coin}",
        "ar": "**\u2068Dynamic Grid\u2069**  يعمل مثل Grid فقط على {coin}", "ru": "**Dynamic Grid**  на {coin} работает только как Grid",
        "ko": "**Dynamic Grid**  {coin}에서는 Grid로만 작동"},
    "Margin, leverage and stop loss stay as you set them.": {
        "zh": "保证金、杠杆和止损保持你的设置。", "fr": "Marge, levier et stop loss restent tels que vous les avez réglés.",
        "ar": "يبقى الهامش والرافعة ووقف الخسارة كما ضبطتها.", "ru": "Маржа, плечо и стоп-лосс останутся как вы задали.",
        "ko": "증거금, 레버리지, 손절은 설정한 그대로 유지됩니다."},
    # ── margin and leverage ──
    "**How much of your {free} may the bot use?**": {
        "zh": "**你的 {free} 中，机器人可以用多少？**", "fr": "**Combien de vos {free} le bot peut-il utiliser ?**",
        "ar": "**كم من رصيدك {free} يستخدم البوت؟**", "ru": "**Сколько из ваших {free} может использовать бот?**",
        "ko": "**{free} 중 봇이 얼마까지 쓸까요?**"},
    "**How much may the bot use?**": {
        "zh": "**机器人可以用多少资金？**", "fr": "**Combien le bot peut-il utiliser ?**", "ar": "**كم يستخدم البوت؟**",
        "ru": "**Сколько может использовать бот?**", "ko": "**봇이 얼마까지 쓸까요?**"},
    "Margin · Market Maker · {network}": {
        "zh": "保证金 · Market Maker · {network}", "fr": "Marge · Market Maker · {network}", "ar": "الهامش · Market Maker · {network}",
        "ru": "Маржа · Market Maker · {network}", "ko": "증거금 · Market Maker · {network}"},
    "{margin} at {leverage}  up to **{orders}** in orders": {
        "zh": "{margin}，{leverage}  挂单最多 **{orders}**", "fr": "{margin} à {leverage}  jusqu'à **{orders}** d'ordres",
        "ar": "{margin} برافعة {leverage}  أوامر حتى **{orders}**", "ru": "{margin} с плечом {leverage}  ордера до **{orders}**",
        "ko": "{margin}, {leverage}  주문 최대 **{orders}**"},
    "{margin} at {leverage}  up to **{orders}** in orders each way": {
        "zh": "{margin}，{leverage}  买卖各最多挂单 **{orders}**", "fr": "{margin} à {leverage}  jusqu'à **{orders}** d'ordres de chaque côté",
        "ar": "{margin} برافعة {leverage}  أوامر حتى **{orders}** في كل اتجاه",
        "ru": "{margin} с плечом {leverage}  ордера до **{orders}** в каждую сторону",
        "ko": "{margin}, {leverage}  매수·매도 각각 주문 최대 **{orders}**"},
    "{margin} at {leverage}  up to **{orders}** each way, limited by your stop loss": {
        "zh": "{margin}，{leverage}  买卖各最多 **{orders}**，受止损限制",
        "fr": "{margin} à {leverage}  jusqu'à **{orders}** de chaque côté, limité par votre stop loss",
        "ar": "{margin} برافعة {leverage}  حتى **{orders}** في كل اتجاه، يحدّها وقف الخسارة",
        "ru": "{margin} с плечом {leverage}  до **{orders}** в каждую сторону, ограничено стоп-лоссом",
        "ko": "{margin}, {leverage}  각각 최대 **{orders}**, 손절에 따라 제한됨"},
    "Tap an amount, or type one from {low} to {high}.": {
        "zh": "点选金额，或输入 {low} 到 {high} 之间的金额。", "fr": "Touchez un montant, ou tapez-en un de {low} à {high}.",
        "ar": "اختر مبلغًا أو اكتب مبلغًا من {low} إلى {high}.", "ru": "Выберите сумму или введите свою, от {low} до {high}.",
        "ko": "금액을 누르거나 {low}에서 {high} 사이로 입력하세요."},
    "Tap an amount, or type one.": {
        "zh": "点选金额，或自行输入。", "fr": "Touchez un montant, ou tapez-en un.", "ar": "اختر مبلغًا أو اكتبه.",
        "ru": "Выберите сумму или введите свою.", "ko": "금액을 누르거나 입력하세요."},
    "The smallest margin on {coin} is {low}. You have too little free for it.": {
        "zh": "{coin} 的最低保证金是 {low}。你的可用资金不够。", "fr": "La marge minimale sur {coin} est de {low}. Votre solde disponible ne suffit pas.",
        "ar": "أقل هامش على {coin} هو {low}. رصيدك المتاح لا يكفي.", "ru": "Минимальная маржа на {coin}: {low}. Свободных средств не хватает.",
        "ko": "{coin}의 최소 증거금은 {low}입니다. 사용 가능한 자금이 부족합니다."},
    "**How much leverage on {coin}?**": {
        "zh": "**{coin} 用多少杠杆？**", "fr": "**Quel levier sur {coin} ?**", "ar": "**كم الرافعة على {coin}؟**",
        "ru": "**Какое плечо на {coin}?**", "ko": "**{coin} 레버리지는 얼마로 할까요?**"},
    "Leverage · Market Maker · {network}": {
        "zh": "杠杆 · Market Maker · {network}", "fr": "Levier · Market Maker · {network}", "ar": "الرافعة · Market Maker · {network}",
        "ru": "Плечо · Market Maker · {network}", "ko": "레버리지 · Market Maker · {network}"},
    "At {leverage}, {margin} trades as **{size}**. Gains, losses and fees grow with it": {
        "zh": "{leverage} 时，{margin} 相当于 **{size}** 的交易。盈利、亏损和手续费同步放大",
        "fr": "À {leverage}, {margin} se tradent comme **{size}**. Gains, pertes et frais augmentent d'autant",
        "ar": "برافعة {leverage} يتداول {margin} كأنه **{size}**. تكبر معه الأرباح والخسائر والرسوم",
        "ru": "С плечом {leverage} {margin} работают как **{size}**. Прибыль, убыток и комиссии растут вместе с ним",
        "ko": "{leverage}에서는 {margin}가 **{size}**로 거래됩니다. 수익, 손실, 수수료도 함께 커집니다"},
    "Your stop loss limits the orders to **{orders}** each way. More leverage does not raise that": {
        "zh": "止损把买卖挂单各限制在 **{orders}**。提高杠杆也不会增加",
        "fr": "Votre stop loss limite les ordres à **{orders}** de chaque côté. Plus de levier n'y change rien",
        "ar": "وقف الخسارة يحدّ الأوامر عند **{orders}** في كل اتجاه. زيادة الرافعة لا ترفع ذلك",
        "ru": "Стоп-лосс ограничивает ордера: **{orders}** в каждую сторону. Большее плечо этого не увеличит",
        "ko": "손절 때문에 주문은 각각 **{orders}**로 제한됩니다. 레버리지를 높여도 늘지 않습니다"},
    "Tap one, or type a number from 1 to {high}.": {
        "zh": "点选一个，或输入 1 到 {high} 的数字。", "fr": "Touchez un choix, ou tapez un nombre de 1 à {high}.",
        "ar": "اختر قيمة أو اكتب رقمًا من 1 إلى {high}.", "ru": "Выберите вариант или введите число от 1 до {high}.",
        "ko": "하나를 누르거나 1에서 {high} 사이의 숫자를 입력하세요."},
    "Tap one. The limit for {coin} is loading.": {
        "zh": "点选一个。{coin} 的上限加载中。", "fr": "Touchez un choix. La limite de {coin} se charge.", "ar": "اختر قيمة. جارٍ تحميل حد {coin}.",
        "ru": "Выберите вариант. Предел для {coin} загружается.", "ko": "하나를 누르세요. {coin} 한도를 불러오는 중입니다."},
    # ── Advanced ──
    "**You can skip this page** · {network}": {
        "zh": "**这一页可以跳过** · {network}", "fr": "**Vous pouvez passer cette page** · {network}", "ar": "**يمكنك تخطي هذه الصفحة** · {network}",
        "ru": "**Эту страницу можно пропустить** · {network}", "ko": "**이 페이지는 건너뛰어도 됩니다** · {network}"},
    "Advanced · Market Maker, {mode}": {
        "zh": "高级 · Market Maker，{mode}", "fr": "Avancé · Market Maker, {mode}", "ar": "متقدم · Market Maker، {mode}",
        "ru": "Дополнительно · Market Maker, {mode}", "ko": "고급 · Market Maker, {mode}"},
    "Orders  **automatic**, {count} of {size}": {
        "zh": "挂单  **自动**，{count} 个，每个 {size}", "fr": "Ordres  **automatique**, {count} de {size}",
        "ar": "الأوامر  **تلقائية**، {count} بقيمة {size} لكل أمر", "ru": "Ордера  **автоматически**, {count} по {size}",
        "ko": "주문  **자동**, {count}개, 개당 {size}"},
    "Orders  **automatic**, {count} of {size} each way": {
        "zh": "挂单  **自动**，买卖各 {count} 个，每个 {size}", "fr": "Ordres  **automatique**, {count} de {size} de chaque côté",
        "ar": "الأوامر  **تلقائية**، {count} في كل اتجاه بقيمة {size} لكل أمر",
        "ru": "Ордера  **автоматически**, {count} по {size} в каждую сторону", "ko": "주문  **자동**, 매수·매도 각각 {count}개, 개당 {size}"},
    "Orders  **{count}** of {size}, set by you": {
        "zh": "挂单  **{count}** 个，每个 {size}，由你设置", "fr": "Ordres  **{count}** de {size}, choisi par vous",
        "ar": "الأوامر  **{count}** بقيمة {size} لكل أمر، من اختيارك", "ru": "Ордера  **{count}** по {size}, задано вами",
        "ko": "주문  **{count}**개, 개당 {size}, 직접 설정함"},
    "Orders  **{count}** of {size} each way, set by you": {
        "zh": "挂单  买卖各 **{count}** 个，每个 {size}，由你设置", "fr": "Ordres  **{count}** de {size} de chaque côté, choisi par vous",
        "ar": "الأوامر  **{count}** في كل اتجاه بقيمة {size} لكل أمر، من اختيارك",
        "ru": "Ордера  **{count}** по {size} в каждую сторону, задано вами", "ko": "주문  매수·매도 각각 **{count}**개, 개당 {size}, 직접 설정함"},
    "Orders  **{count}** of {size}, the most here. You set {chosen}": {
        "zh": "挂单  **{count}** 个，每个 {size}，这里的最大值。你设置的是 {chosen}",
        "fr": "Ordres  **{count}** de {size}, le maximum ici. Vous avez choisi {chosen}",
        "ar": "الأوامر  **{count}** بقيمة {size} لكل أمر، وهو الأقصى هنا. اخترت {chosen}",
        "ru": "Ордера  **{count}** по {size}, максимум здесь. Вы задали {chosen}",
        "ko": "주문  **{count}**개, 개당 {size}, 여기서 가장 많은 수입니다. 설정값은 {chosen}"},
    "Orders  **{count}** of {size} each way, the most here. You set {chosen}": {
        "zh": "挂单  买卖各 **{count}** 个，每个 {size}，这里的最大值。你设置的是 {chosen}",
        "fr": "Ordres  **{count}** de {size} de chaque côté, le maximum ici. Vous avez choisi {chosen}",
        "ar": "الأوامر  **{count}** في كل اتجاه بقيمة {size} لكل أمر، وهو الأقصى هنا. اخترت {chosen}",
        "ru": "Ордера  **{count}** по {size} в каждую сторону, максимум здесь. Вы задали {chosen}",
        "ko": "주문  매수·매도 각각 **{count}**개, 개당 {size}, 여기서 가장 많은 수입니다. 설정값은 {chosen}"},
    "While the price runs one way  **{count}** of {size} each way": {
        "zh": "单边行情时  买卖各 **{count}** 个，每个 {size}", "fr": "Quand le prix part dans un seul sens  **{count}** de {size} de chaque côté",
        "ar": "عندما يندفع السعر في اتجاه واحد  **{count}** في كل اتجاه بقيمة {size} لكل أمر",
        "ru": "Пока цена идёт в одну сторону  **{count}** по {size} в каждую сторону",
        "ko": "가격이 한 방향으로 달리는 동안  매수·매도 각각 **{count}**개, 개당 {size}"},
    "Orders  **{count}** of {size}, too small. Nado takes {least} or more": {
        "zh": "挂单  **{count}** 个，每个 {size}，太小。Nado 只接受 {least} 或以上",
        "fr": "Ordres  **{count}** de {size}, trop petits. Nado accepte {least} ou plus",
        "ar": "الأوامر  **{count}** بقيمة {size} لكل أمر، أصغر من اللازم. يقبل \u2068Nado\u2069 {least} أو أكثر",
        "ru": "Ордера  **{count}** по {size}, слишком малы. Nado принимает от {least}",
        "ko": "주문  **{count}**개, 개당 {size}, 너무 작습니다. Nado는 {least} 이상만 받습니다"},
    "Orders  **{count}** of {size} each way, too small. Nado takes {least} or more": {
        "zh": "挂单  买卖各 **{count}** 个，每个 {size}，太小。Nado 只接受 {least} 或以上",
        "fr": "Ordres  **{count}** de {size} de chaque côté, trop petits. Nado accepte {least} ou plus",
        "ar": "الأوامر  **{count}** في كل اتجاه بقيمة {size} لكل أمر، أصغر من اللازم. يقبل \u2068Nado\u2069 {least} أو أكثر",
        "ru": "Ордера  **{count}** по {size} в каждую сторону, слишком малы. Nado принимает от {least}",
        "ko": "주문  매수·매도 각각 **{count}**개, 개당 {size}, 너무 작습니다. Nado는 {least} 이상만 받습니다"},
    "While the price runs one way  **none**. They would be too small": {
        "zh": "单边行情时  **没有挂单**，因为每个都会太小", "fr": "Quand le prix part dans un seul sens  **aucun**. Ils seraient trop petits",
        "ar": "عندما يندفع السعر في اتجاه واحد  **لا أوامر**. ستكون أصغر من اللازم",
        "ru": "Пока цена идёт в одну сторону  **нет**. Они были бы слишком малы",
        "ko": "가격이 한 방향으로 달리는 동안  **없음**. 주문이 너무 작아집니다"},
    "Stops adding at  about **{amount}**": {
        "zh": "停止加仓  约 **{amount}**", "fr": "N'ajoute plus à partir d'environ  **{amount}**", "ar": "يتوقف عن الزيادة عند  نحو **{amount}**",
        "ru": "Перестаёт добавлять  около **{amount}**", "ko": "추가 중단  약 **{amount}**"},
    "Stops adding at  about **{amount}**, except while the price runs one way": {
        "zh": "停止加仓  约 **{amount}**，单边行情时除外",
        "fr": "N'ajoute plus à partir d'environ  **{amount}**, sauf quand le prix part dans un seul sens",
        "ar": "يتوقف عن الزيادة عند  نحو **{amount}**، إلا عندما يندفع السعر في اتجاه واحد",
        "ru": "Перестаёт добавлять  около **{amount}**, кроме движения цены в одну сторону",
        "ko": "추가 중단  약 **{amount}**, 가격이 한 방향으로 달리는 동안은 제외"},
    "If every order fills first  up to **{amount}**": {
        "zh": "如果所有挂单先成交  最多 **{amount}**", "fr": "Si tous les ordres passent avant  jusqu'à **{amount}**",
        "ar": "إذا نُفذت كل الأوامر قبل ذلك  حتى **{amount}**", "ru": "Если раньше исполнятся все ордера  до **{amount}**",
        "ko": "그 전에 모든 주문이 체결되면  최대 **{amount}**"},
    "Orders: {value}": {"zh": "挂单：{value}", "fr": "Ordres : {value}", "ar": "الأوامر: \u200e{value}", "ru": "Ордера: {value}", "ko": "주문: {value}"},
    "**How many orders should the bot place?**": {
        "zh": "**机器人挂多少个单？**", "fr": "**Combien d'ordres le bot doit-il placer ?**", "ar": "**كم أمرًا يضع البوت؟**",
        "ru": "**Сколько ордеров ставить боту?**", "ko": "**봇이 주문을 몇 개 낼까요?**"},
    "Orders · Market Maker, {mode} · {network}": {
        "zh": "挂单 · Market Maker，{mode} · {network}", "fr": "Ordres · Market Maker, {mode} · {network}",
        "ar": "الأوامر · Market Maker، {mode} · {network}", "ru": "Ордера · Market Maker, {mode} · {network}",
        "ko": "주문 · Market Maker, {mode} · {network}"},
    "The money is split over the orders, so more orders means smaller ones.": {
        "zh": "资金会分到各个挂单，所以挂单越多，每个越小。", "fr": "L'argent est réparti entre les ordres : plus il y en a, plus ils sont petits.",
        "ar": "يُقسَّم المال على الأوامر، فكلما زاد عددها صغر حجم كل أمر.", "ru": "Деньги делятся между ордерами: чем их больше, тем они меньше.",
        "ko": "금액을 주문마다 나누므로 주문이 많을수록 하나의 크기는 작아집니다."},
    "Tap one, or type a number.": {
        "zh": "点选一个，或输入数字。", "fr": "Touchez un choix, ou tapez un nombre.", "ar": "اختر قيمة أو اكتب رقمًا.",
        "ru": "Выберите вариант или введите число.", "ko": "하나를 누르거나 숫자를 입력하세요."},
    "Your margin is too small for one order. Raise the margin or the leverage first.": {
        "zh": "你的保证金连一个挂单都不够。请先提高保证金或杠杆。",
        "fr": "Votre marge est trop petite pour un seul ordre. Augmentez d'abord la marge ou le levier.",
        "ar": "هامشك أصغر من أن يكفي لأمر واحد. ارفع الهامش أو الرافعة أولًا.",
        "ru": "Вашей маржи не хватает даже на один ордер. Сначала увеличьте маржу или плечо.",
        "ko": "증거금이 주문 하나에도 부족합니다. 먼저 증거금이나 레버리지를 올리세요."},
    "Your margin is enough for one order only.": {
        "zh": "你的保证金只够一个挂单。", "fr": "Votre marge ne suffit que pour un seul ordre.", "ar": "هامشك يكفي لأمر واحد فقط.",
        "ru": "Вашей маржи хватает только на один ордер.", "ko": "증거금이 주문 하나에만 충분합니다."},
    "A change here also applies to your running Market Maker at once, as a percent of the margin it started with.": {
        "zh": "这里的更改也会立即用于你正在运行的 Market Maker，按它启动时的保证金百分比计算。",
        "fr": "Un changement ici s'applique aussi tout de suite à votre Market Maker en cours, en pourcentage de sa marge de départ.",
        "ar": "ينطبق أي تغيير هنا فورًا على Market Maker الذي يعمل الآن أيضًا، كنسبة من الهامش الذي بدأ به.",
        "ru": "Изменение здесь сразу действует и для работающего Market Maker, в процентах от маржи, с которой он запущен.",
        "ko": "여기서 바꾸면 실행 중인 Market Maker에도 바로 적용되며, 시작할 때의 증거금에 대한 퍼센트로 계산됩니다."},
    "Order gap  **automatic**, {gap} or wider": {
        "zh": "订单间距  **自动**，{gap} 或更宽", "fr": "Écart des ordres  **automatique**, {gap} ou plus",
        "ar": "المسافة بين الأوامر  **تلقائية**، {gap} أو أوسع", "ru": "Шаг ордеров  **автоматический**, {gap} или шире",
        "ko": "주문 간격  **자동**, {gap} 이상"},
    "Order gap  **{gap}**": {
        "zh": "订单间距  **{gap}**", "fr": "Écart des ordres  **{gap}**", "ar": "المسافة بين الأوامر  **{gap}**", "ru": "Шаг ордеров  **{gap}**",
        "ko": "주문 간격  **{gap}**"},
    "Order gap  **{gap}**, set by you": {
        "zh": "订单间距  **{gap}**，由你设置", "fr": "Écart des ordres  **{gap}**, choisi par vous", "ar": "المسافة بين الأوامر  **{gap}**، من اختيارك",
        "ru": "Шаг ордеров  **{gap}**, задан вами", "ko": "주문 간격  **{gap}**, 직접 설정함"},
    "Order gap  **{gap}**, set by you. {wider} while the price runs one way": {
        "zh": "订单间距  **{gap}**，由你设置。单边行情时为 {wider}",
        "fr": "Écart des ordres  **{gap}**, choisi par vous. {wider} quand le prix part dans un seul sens",
        "ar": "المسافة بين الأوامر  **{gap}**، من اختيارك. {wider} عندما يندفع السعر في اتجاه واحد",
        "ru": "Шаг ордеров  **{gap}**, задан вами. {wider}, пока цена идёт в одну сторону",
        "ko": "주문 간격  **{gap}**, 직접 설정함. 가격이 한 방향으로 달리는 동안에는 {wider}"},
    "Runs Grid while the price moves sideways. When the price runs one way, Dynamic Grid closes the position and waits, because this margin is too small for Reverse Grid. It loses when the price keeps changing.": {
        "zh": "价格横盘时运行 Grid。价格单边运行时，Dynamic Grid 会平仓并等待，因为这笔保证金不够运行 Reverse Grid。价格反复变化时会亏损。",
        "fr": "Utilise Grid quand le prix évolue sans direction. Quand le prix part dans un seul sens, Dynamic Grid ferme la position et attend, car cette marge est trop petite pour Reverse Grid. Il perd quand le prix change sans cesse.",
        "ar": "يشغّل \u2068Grid\u2069 عندما يتحرك السعر عرضيًا. وعندما يندفع السعر في اتجاه واحد، يغلق \u2068Dynamic Grid\u2069 المركز وينتظر، لأن هذا الهامش أصغر من أن يكفي \u2068Reverse Grid\u2069. يخسر عندما يستمر السعر في التغيّر.",
        "ru": "Работает как Grid, пока цена стоит в боковике. Когда цена идёт в одну сторону, Dynamic Grid закрывает позицию и ждёт, потому что эта маржа мала для Reverse Grid. Теряет, когда цена постоянно меняется.",
        "ko": "가격이 횡보하는 동안 Grid를 실행합니다. 가격이 한 방향으로 달리면 Dynamic Grid는 포지션을 닫고 기다립니다. 이 증거금은 Reverse Grid를 실행하기에 너무 작기 때문입니다. 가격이 계속 바뀌면 손실이 납니다."},
    "Order gap  **{gap}**, the smallest here. You set {chosen}": {
        "zh": "订单间距  **{gap}**，这里的最小值。你设置的是 {chosen}", "fr": "Écart des ordres  **{gap}**, le minimum ici. Vous avez choisi {chosen}",
        "ar": "المسافة بين الأوامر  **{gap}**، وهي الأصغر هنا. اخترت {chosen}", "ru": "Шаг ордеров  **{gap}**, минимум здесь. Вы задали {chosen}",
        "ko": "주문 간격  **{gap}**, 여기서 가장 작은 값입니다. 설정값은 {chosen}"},
    "Take profit  **{profit}**": {
        "zh": "止盈  **{profit}**", "fr": "Take profit  **{profit}**", "ar": "جني الأرباح  **{profit}**", "ru": "Тейк-профит  **{profit}**",
        "ko": "익절  **{profit}**"},
    "Take profit  **{profit}** after fees": {
        "zh": "止盈  扣除手续费后 **{profit}**", "fr": "Take profit  **{profit}** après frais", "ar": "جني الأرباح  **{profit}** بعد الرسوم",
        "ru": "Тейк-профит  **{profit}** после комиссий", "ko": "익절  수수료 차감 후 **{profit}**"},
    "Time limit  **{limit}**": {
        "zh": "时限  **{limit}**", "fr": "Durée max  **{limit}**", "ar": "الحد الزمني  **{limit}**", "ru": "Срок  **{limit}**",
        "ko": "시간 제한  **{limit}**"},
    "Time limit  **{limit}**, then it closes its position": {
        "zh": "时限  **{limit}**，到时平仓", "fr": "Durée max  **{limit}**, puis il ferme sa position",
        "ar": "الحد الزمني  **{limit}**، ثم يغلق مركزه", "ru": "Срок  **{limit}**, затем он закроет позицию",
        "ko": "시간 제한  **{limit}**, 이후 포지션을 닫음"},
    "Holds at most  about **{amount}**": {
        "zh": "最多持有  约 **{amount}**", "fr": "Détient au plus  environ **{amount}**", "ar": "أقصى ما يحتفظ به  نحو **{amount}**",
        "ru": "Держит не больше  около **{amount}**", "ko": "최대 보유  약 **{amount}**"},
    "Holds at most  **{amount}**": {
        "zh": "最多持有  **{amount}**", "fr": "Détient au plus  **{amount}**", "ar": "أقصى ما يحتفظ به  **{amount}**",
        "ru": "Держит не больше  **{amount}**", "ko": "최대 보유  **{amount}**"},
    "Order gap: {value}": {"zh": "订单间距：{value}", "fr": "Écart : {value}", "ar": "المسافة: \u200e{value}", "ru": "Шаг ордеров: {value}", "ko": "주문 간격: {value}"},
    "Time limit: {limit}": {"zh": "时限：{limit}", "fr": "Durée max : {limit}", "ar": "الحد الزمني: \u200e{limit}", "ru": "Срок: {limit}", "ko": "시간 제한: {limit}"},
    "Auto": {"zh": "自动", "fr": "Auto", "ar": "تلقائي", "ru": "Авто", "ko": "자동"},
    "**How far apart should the orders be?**": {
        "zh": "**订单之间隔多远？**", "fr": "**Quel écart entre les ordres ?**", "ar": "**كم تكون المسافة بين الأوامر؟**",
        "ru": "**На каком расстоянии ставить ордера?**", "ko": "**주문 간격을 얼마로 할까요?**"},
    "Order gap · Market Maker, {mode} · {network}": {
        "zh": "订单间距 · Market Maker，{mode} · {network}", "fr": "Écart des ordres · Market Maker, {mode} · {network}",
        "ar": "المسافة بين الأوامر · Market Maker، {mode} · {network}", "ru": "Шаг ордеров · Market Maker, {mode} · {network}",
        "ko": "주문 간격 · Market Maker, {mode} · {network}"},
    "A wider gap needs a bigger price move for each trade, so the bot trades less often. A gap smaller than the fees cannot earn.": {
        "zh": "间距越宽，每笔成交需要的价格波动越大，交易就越少。间距小于手续费时赚不到钱。",
        "fr": "Un écart plus large demande un mouvement plus grand pour chaque trade, donc le bot trade moins souvent. Un écart plus petit que les frais ne peut rien gagner.",
        "ar": "المسافة الأوسع تحتاج إلى حركة سعر أكبر لكل صفقة، فيتداول البوت أقل. والمسافة الأصغر من الرسوم لا يمكن أن تربح.",
        "ru": "При более широком шаге для каждой сделки нужно большее движение цены, поэтому бот торгует реже. Шаг меньше комиссий не может принести прибыль.",
        "ko": "간격이 넓을수록 거래마다 더 큰 가격 움직임이 필요해 거래가 줄어듭니다. 간격이 수수료보다 작으면 수익을 낼 수 없습니다."},
    "**At what profit should the bot stop?**": {
        "zh": "**盈利多少时停止机器人？**", "fr": "**À quel gain le bot doit-il s'arrêter ?**", "ar": "**عند أي ربح يتوقف البوت؟**",
        "ru": "**При какой прибыли остановить бота?**", "ko": "**수익이 얼마일 때 봇을 멈출까요?**"},
    "Take profit · Market Maker, {mode} · {network}": {
        "zh": "止盈 · Market Maker，{mode} · {network}", "fr": "Take profit · Market Maker, {mode} · {network}",
        "ar": "جني الأرباح · Market Maker، {mode} · {network}", "ru": "Тейк-профит · Market Maker, {mode} · {network}",
        "ko": "익절 · Market Maker, {mode} · {network}"},
    "At the take profit it cancels its orders, closes its position and stays off. The percent is of your margin.": {
        "zh": "到达止盈时，它会撤销挂单、平仓并保持停止。百分比按保证金计算。",
        "fr": "Au take profit, il annule ses ordres, ferme sa position et reste arrêté. Le pourcentage porte sur votre marge.",
        "ar": "عند جني الأرباح يلغي أوامره ويغلق مركزه ويبقى متوقفًا. النسبة من هامشك.",
        "ru": "На тейк-профите он отменяет ордера, закрывает позицию и больше не запускается сам. Процент считается от маржи.",
        "ko": "익절에 닿으면 주문을 취소하고 포지션을 닫은 뒤 멈춰 있습니다. 퍼센트는 증거금 기준입니다."},
    "**How long may the bot run?**": {
        "zh": "**机器人运行多久？**", "fr": "**Combien de temps le bot peut-il tourner ?**", "ar": "**كم من الوقت يعمل البوت؟**",
        "ru": "**Сколько времени может работать бот?**", "ko": "**봇을 얼마 동안 실행할까요?**"},
    "Time limit · Market Maker, {mode} · {network}": {
        "zh": "时限 · Market Maker，{mode} · {network}", "fr": "Durée max · Market Maker, {mode} · {network}",
        "ar": "الحد الزمني · Market Maker، {mode} · {network}", "ru": "Срок · Market Maker, {mode} · {network}",
        "ko": "시간 제한 · Market Maker, {mode} · {network}"},
    "At the time limit it cancels its orders, closes its position at the market price and stays off.": {
        "zh": "到达时限时，它会撤销挂单、按市价平仓并保持停止。",
        "fr": "À la fin de la durée max, il annule ses ordres, ferme sa position au prix du marché et reste arrêté.",
        "ar": "عند الحد الزمني يلغي أوامره ويغلق مركزه بسعر السوق ويبقى متوقفًا.",
        "ru": "По истечении срока он отменяет ордера, закрывает позицию по рыночной цене и больше не запускается сам.",
        "ko": "시간 제한에 도달하면 주문을 취소하고 시장가로 포지션을 닫은 뒤 멈춰 있습니다."},
    "Tap one, or type the hours, up to {hours}.": {
        "zh": "点选一个，或输入小时数，最多 {hours}。", "fr": "Touchez un choix, ou tapez les heures, {hours} au plus.",
        "ar": "اختر قيمة أو اكتب عدد الساعات، حتى {hours}.", "ru": "Выберите вариант или введите часы, не больше {hours}.",
        "ko": "하나를 누르거나 시간을 입력하세요. 최대 {hours}시간."},
    # ── review and start ──
    "**Start a {mode} on {coin}?** · {network}": {
        "zh": "**在 {coin} 上启动 {mode}？** · {network}", "fr": "**Démarrer {mode} sur {coin} ?** · {network}",
        "ar": "**بدء {mode} على {coin}؟** · {network}", "ru": "**Запустить {mode} на {coin}?** · {network}",
        "ko": "**{coin}에서 {mode}를 시작할까요?** · {network}"},
    "The numbers changed, so nothing was started. Check them again.": {
        "zh": "数据已变化，因此没有启动任何机器人。请重新检查。", "fr": "Les chiffres ont changé, donc rien n'a démarré. Vérifiez-les à nouveau.",
        "ar": "تغيّرت الأرقام، لذلك لم يبدأ شيء. راجعها من جديد.", "ru": "Цифры изменились, поэтому ничего не запущено. Проверьте их ещё раз.",
        "ko": "수치가 바뀌어 아무것도 시작하지 않았습니다. 다시 확인하세요."},
    "Margin  **{margin}** at {leverage}, up to {orders} in orders": {
        "zh": "保证金  **{margin}**，{leverage}，挂单最多 {orders}", "fr": "Marge  **{margin}** à {leverage}, jusqu'à {orders} d'ordres",
        "ar": "الهامش  **{margin}** برافعة {leverage}، أوامر حتى {orders}", "ru": "Маржа  **{margin}** с плечом {leverage}, ордера до {orders}",
        "ko": "증거금  **{margin}**, {leverage}, 주문 최대 {orders}"},
    "Margin  **{margin}** at {leverage}, up to {orders} in orders each way": {
        "zh": "保证金  **{margin}**，{leverage}，买卖各最多挂单 {orders}",
        "fr": "Marge  **{margin}** à {leverage}, jusqu'à {orders} d'ordres de chaque côté",
        "ar": "الهامش  **{margin}** برافعة {leverage}، أوامر حتى {orders} في كل اتجاه",
        "ru": "Маржа  **{margin}** с плечом {leverage}, ордера до {orders} в каждую сторону",
        "ko": "증거금  **{margin}**, {leverage}, 매수·매도 각각 주문 최대 {orders}"},
    "Margin  **{margin}** at {leverage}, up to {orders} each way, limited by your stop loss": {
        "zh": "保证金  **{margin}**，{leverage}，买卖各最多 {orders}，受止损限制",
        "fr": "Marge  **{margin}** à {leverage}, jusqu'à {orders} de chaque côté, limité par votre stop loss",
        "ar": "الهامش  **{margin}** برافعة {leverage}، حتى {orders} في كل اتجاه، يحدّها وقف الخسارة",
        "ru": "Маржа  **{margin}** с плечом {leverage}, до {orders} в каждую сторону, ограничено стоп-лоссом",
        "ko": "증거금  **{margin}**, {leverage}, 각각 최대 {orders}, 손절에 따라 제한됨"},
    "Fees  **{low} to {high}** of each trade, Nadobro's {part} included": {
        "zh": "手续费  每笔成交的 **{low} 到 {high}**，已含 Nadobro 的 {part}",
        "fr": "Frais  **{low} à {high}** de chaque trade, dont {part} pour Nadobro",
        "ar": "الرسوم  **{low} إلى {high}** من كل صفقة، وتشمل حصة Nadobro وهي {part}",
        "ru": "Комиссии  **{low}–{high}** от каждой сделки, включая {part} Nadobro",
        "ko": "수수료  거래마다 **{low}~{high}**, Nadobro 몫 {part} 포함"},
    "Fees  **{low} to {high}** of each trade": {
        "zh": "手续费  每笔成交的 **{low} 到 {high}**", "fr": "Frais  **{low} à {high}** de chaque trade", "ar": "الرسوم  **{low} إلى {high}** من كل صفقة",
        "ru": "Комиссии  **{low}–{high}** от каждой сделки", "ko": "수수료  거래마다 **{low}~{high}**"},
    "Fees  **{cost}**": {"zh": "手续费  **{cost}**", "fr": "Frais  **{cost}**", "ar": "الرسوم  **{cost}**", "ru": "Комиссии  **{cost}**", "ko": "수수료  **{cost}**"},
    "At the stop loss it cancels its orders and closes at the market price. In a fast market you can lose more than {loss}.": {
        "zh": "到达止损时，它会撤销挂单并按市价平仓。行情剧烈时，亏损可能超过 {loss}。",
        "fr": "Au stop loss, il annule ses ordres et ferme au prix du marché. Si le marché va vite, vous pouvez perdre plus de {loss}.",
        "ar": "عند وقف الخسارة يلغي أوامره ويغلق بسعر السوق. في سوق سريع قد تخسر أكثر من {loss}.",
        "ru": "На стоп-лоссе он отменяет ордера и закрывает позицию по рыночной цене. На быстром рынке убыток может превысить {loss}.",
        "ko": "손절에 닿으면 주문을 취소하고 시장가로 닫습니다. 시장이 급변하면 {loss}보다 더 잃을 수 있습니다."},
    "At the safety limit it cancels its orders and closes at the market price. In a fast market you can lose more than {loss}.": {
        "zh": "到达安全上限时，它会撤销挂单并按市价平仓。行情剧烈时，亏损可能超过 {loss}。",
        "fr": "À la limite de sécurité, il annule ses ordres et ferme au prix du marché. Si le marché va vite, vous pouvez perdre plus de {loss}.",
        "ar": "عند حد الأمان يلغي أوامره ويغلق بسعر السوق. في سوق سريع قد تخسر أكثر من {loss}.",
        "ru": "На защитном лимите он отменяет ордера и закрывает позицию по рыночной цене. На быстром рынке убыток может превысить {loss}.",
        "ko": "안전 한도에 닿으면 주문을 취소하고 시장가로 닫습니다. 시장이 급변하면 {loss}보다 더 잃을 수 있습니다."},
    "If Nadobro restarts, the bot stops and its position stays open. You get a message.": {
        "zh": "如果 Nadobro 重启，机器人会停止，仓位保持不变。你会收到消息。",
        "fr": "Si Nadobro redémarre, le bot s'arrête et sa position reste ouverte. Vous recevez un message.",
        "ar": "إذا أُعيد تشغيل Nadobro يتوقف البوت ويبقى مركزه مفتوحًا. تصلك رسالة.",
        "ru": "Если Nadobro перезапустится, бот остановится, а его позиция останется открытой. Вы получите сообщение.",
        "ko": "Nadobro가 재시작되면 봇은 멈추고 포지션은 열린 채로 남습니다. 메시지로 알려 드립니다."},
    "**Starting a {mode} on {coin}** · {network}": {
        "zh": "**正在 {coin} 上启动 {mode}** · {network}", "fr": "**Démarrage de {mode} sur {coin}** · {network}",
        "ar": "**جارٍ بدء {mode} على {coin}** · {network}", "ru": "**Запускаем {mode} на {coin}** · {network}",
        "ko": "**{coin}에서 {mode} 시작 중** · {network}"},
    "🟡 Market Maker starting": {
        "zh": "🟡 Market Maker 正在启动", "fr": "🟡 Market Maker démarre", "ar": "🟡 \u2068Market Maker\u2069 قيد البدء", "ru": "🟡 Market Maker запускается",
        "ko": "🟡 Market Maker 시작 중"},
    "This message changes when the bot runs, or says why it did not start. You can leave now.": {
        "zh": "机器人运行后，这条消息会更新；如果没有启动，会说明原因。你现在可以离开。",
        "fr": "Ce message change quand le bot tourne, ou dit pourquoi il n'a pas démarré. Vous pouvez partir.",
        "ar": "تتغير هذه الرسالة عندما يعمل البوت، أو توضح لماذا لم يبدأ. يمكنك المغادرة الآن.",
        "ru": "Это сообщение изменится, когда бот заработает, или объяснит, почему он не запустился. Можно уходить.",
        "ko": "봇이 실행되면 이 메시지가 바뀌고, 시작하지 못하면 이유를 알려 줍니다. 이제 나가도 됩니다."},
    # ── refusals ──
    "**Not enough free for this setup** · {network}": {
        "zh": "**可用资金不够这个设置** · {network}", "fr": "**Pas assez de fonds disponibles pour ce réglage** · {network}",
        "ar": "**الرصيد المتاح لا يكفي لهذا الإعداد** · {network}", "ru": "**Свободных средств не хватает для этих настроек** · {network}",
        "ko": "**이 설정을 쓰기에 사용 가능 금액이 부족합니다** · {network}"},
    "It fits with {margin} margin: up to {orders} in orders, stop loss {loss}.": {
        "zh": "保证金 {margin} 就可以：挂单最多 {orders}，止损 {loss}。", "fr": "Cela passe avec {margin} de marge : jusqu'à {orders} d'ordres, stop loss {loss}.",
        "ar": "يكفي هامش {margin}: أوامر حتى {orders}، وقف الخسارة {loss}.", "ru": "Подойдёт маржа {margin}: ордера до {orders}, стоп-лосс {loss}.",
        "ko": "증거금 {margin}이면 가능합니다. 주문 최대 {orders}, 손절 {loss}."},
    "It fits with {margin} margin: up to {orders} in orders each way, stop loss {loss}.": {
        "zh": "保证金 {margin} 就可以：买卖各最多挂单 {orders}，止损 {loss}。",
        "fr": "Cela passe avec {margin} de marge : jusqu'à {orders} d'ordres de chaque côté, stop loss {loss}.",
        "ar": "يكفي هامش {margin}: أوامر حتى {orders} في كل اتجاه، وقف الخسارة {loss}.",
        "ru": "Подойдёт маржа {margin}: ордера до {orders} в каждую сторону, стоп-лосс {loss}.",
        "ko": "증거금 {margin}이면 가능합니다. 매수·매도 각각 주문 최대 {orders}, 손절 {loss}."},
    "It fits with {margin} margin: up to {orders} in orders.": {
        "zh": "保证金 {margin} 就可以：挂单最多 {orders}。", "fr": "Cela passe avec {margin} de marge : jusqu'à {orders} d'ordres.",
        "ar": "يكفي هامش {margin}: أوامر حتى {orders}.", "ru": "Подойдёт маржа {margin}: ордера до {orders}.",
        "ko": "증거금 {margin}이면 가능합니다. 주문 최대 {orders}."},
    "It fits with {margin} margin: up to {orders} in orders each way.": {
        "zh": "保证金 {margin} 就可以：买卖各最多挂单 {orders}。", "fr": "Cela passe avec {margin} de marge : jusqu'à {orders} d'ordres de chaque côté.",
        "ar": "يكفي هامش {margin}: أوامر حتى {orders} في كل اتجاه.", "ru": "Подойдёт маржа {margin}: ордера до {orders} в каждую сторону.",
        "ko": "증거금 {margin}이면 가능합니다. 매수·매도 각각 주문 최대 {orders}."},
    "The smallest setup on {coin} does not fit either.": {
        "zh": "{coin} 的最小设置也不够。", "fr": "Même le plus petit réglage sur {coin} ne passe pas.", "ar": "حتى أصغر إعداد على {coin} لا يكفي له الرصيد.",
        "ru": "Не хватает даже на самый маленький вариант на {coin}.", "ko": "{coin}의 가장 작은 설정도 자금이 부족합니다."},
    "Use {margin} margin": {
        "zh": "使用 {margin} 保证金", "fr": "Utiliser {margin} de marge", "ar": "استخدم هامش {margin}", "ru": "Взять маржу {margin}", "ko": "증거금 {margin} 사용"},
    "Add funds on Nado": {
        "zh": "在 Nado 充值", "fr": "Ajouter des fonds sur Nado", "ar": "أضف رصيدًا على Nado", "ru": "Пополнить на Nado", "ko": "Nado에서 입금"},
    "**{margin} is too little for {coin}** · {network}": {
        "zh": "**{margin} 对 {coin} 来说太少** · {network}", "fr": "**{margin}, c'est trop peu pour {coin}** · {network}",
        "ar": "**{margin} قليل جدًا على {coin}** · {network}", "ru": "**{margin} — мало для {coin}** · {network}", "ko": "**{margin}는 {coin}에 너무 적습니다** · {network}"},
    "Smallest margin at {leverage}  **{low}**": {
        "zh": "{leverage} 的最低保证金  **{low}**", "fr": "Marge minimale à {leverage}  **{low}**", "ar": "أقل هامش برافعة {leverage}  **{low}**",
        "ru": "Минимальная маржа с плечом {leverage}  **{low}**", "ko": "{leverage} 최소 증거금  **{low}**"},
    "Smallest order on Nado  **{order}**": {
        "zh": "Nado 最小订单  **{order}**", "fr": "Ordre minimal sur Nado  **{order}**", "ar": "أصغر أمر على Nado  **{order}**",
        "ru": "Минимальный ордер на Nado  **{order}**", "ko": "Nado 최소 주문  **{order}**"},
    "The margin is split over several orders, and each one must be large enough for Nado.": {
        "zh": "保证金会分到多个订单，每个订单都必须达到 Nado 的最低金额。",
        "fr": "La marge est répartie sur plusieurs ordres, et chacun doit atteindre le minimum de Nado.",
        "ar": "يُقسَّم الهامش على عدة أوامر، ويجب أن يبلغ كل أمر الحد الأدنى في Nado.",
        "ru": "Маржа делится на несколько ордеров, и каждый должен быть не меньше минимума Nado.",
        "ko": "증거금은 여러 주문으로 나뉘며, 각 주문이 Nado의 최소 금액을 넘어야 합니다."},
    "**{bot} is already running on {coin}** · {network}": {
        "zh": "**{bot} 已在 {coin} 上运行** · {network}", "fr": "**{bot} tourne déjà sur {coin}** · {network}", "ar": "**{bot} يعمل بالفعل على {coin}** · {network}",
        "ru": "**{bot} уже работает на {coin}** · {network}", "ko": "**{bot} 봇이 이미 {coin}에서 실행 중입니다** · {network}"},
    "Only one bot can run at a time, so nothing was started. Open it to stop it, then start this one.": {
        "zh": "同一时间只能运行一个机器人，因此没有启动。先打开并停止它，再启动这个。",
        "fr": "Un seul bot peut tourner à la fois, donc rien n'a démarré. Ouvrez-le pour l'arrêter, puis démarrez celui-ci.",
        "ar": "لا يعمل إلا بوت واحد في الوقت نفسه، لذلك لم يبدأ شيء. افتحه لإيقافه ثم ابدأ هذا.",
        "ru": "Одновременно работает только один бот, поэтому ничего не запущено. Откройте его, остановите и запустите этот.",
        "ko": "봇은 한 번에 하나만 실행할 수 있어 아무것도 시작하지 않았습니다. 열어서 중지한 뒤 이 봇을 시작하세요."},
    "**{bot} on {coin} is still stopping** · {network}": {
        "zh": "**{coin} 上的 {bot} 仍在停止** · {network}", "fr": "**{bot} sur {coin} est encore en cours d'arrêt** · {network}",
        "ar": "**{bot} على {coin} ما زال يتوقف** · {network}", "ru": "**{bot} на {coin} ещё останавливается** · {network}",
        "ko": "**{coin}의 {bot} 봇이 아직 중지 중입니다** · {network}"},
    "It is cancelling its orders and closing its position. A new bot can start when that is done.": {
        "zh": "它正在撤销挂单并平仓。完成后才能启动新的机器人。", "fr": "Il annule ses ordres et ferme sa position. Un nouveau bot pourra démarrer ensuite.",
        "ar": "يلغي أوامره ويغلق مركزه. يمكن بدء بوت جديد بعد أن ينتهي ذلك.", "ru": "Он отменяет ордера и закрывает позицию. Новый бот можно запустить после этого.",
        "ko": "주문을 취소하고 포지션을 닫는 중입니다. 끝나면 새 봇을 시작할 수 있습니다."},
    "**You already have a {coin} position** · {network}": {
        "zh": "**你已有 {coin} 仓位** · {network}", "fr": "**Vous avez déjà une position {coin}** · {network}", "ar": "**لديك مركز {coin} بالفعل** · {network}",
        "ru": "**У вас уже есть позиция {coin}** · {network}", "ko": "**이미 {coin} 포지션이 있습니다** · {network}"},
    "Open now  **{size}** long, {value}": {
        "zh": "当前仓位  **{size}** 多单，{value}", "fr": "Ouvert  **{size}** long, {value}", "ar": "مفتوح الآن  مركز شراء **{size}**، {value}",
        "ru": "Открыто  лонг **{size}**, {value}", "ko": "현재 보유  **{size}** 롱, {value}"},
    "Open now  **{size}** short, {value}": {
        "zh": "当前仓位  **{size}** 空单，{value}", "fr": "Ouvert  **{size}** short, {value}", "ar": "مفتوح الآن  مركز بيع **{size}**، {value}",
        "ru": "Открыто  шорт **{size}**, {value}", "ko": "현재 보유  **{size}** 숏, {value}"},
    "Nado keeps one {coin} position per account, so the bot would trade with yours. Nothing was started. Close it first, or pick another market.": {
        "zh": "Nado 每个账户只保留一个 {coin} 仓位，机器人会动用你的仓位。没有启动任何机器人。请先平仓，或选择其他市场。",
        "fr": "Nado garde une seule position {coin} par compte, donc le bot traderait avec la vôtre. Rien n'a démarré. Fermez-la d'abord, ou choisissez un autre marché.",
        "ar": "يحتفظ Nado بمركز {coin} واحد لكل حساب، لذلك كان البوت سيتداول بمركزك. لم يبدأ شيء. أغلقه أولًا أو اختر سوقًا آخر.",
        "ru": "Nado держит одну позицию {coin} на счёт, и бот торговал бы вашей. Ничего не запущено. Сначала закройте её или выберите другой рынок.",
        "ko": "Nado는 계정당 {coin} 포지션을 하나만 유지하므로 봇이 내 포지션으로 거래하게 됩니다. 아무것도 시작하지 않았습니다. 먼저 닫거나 다른 마켓을 선택하세요."},
    "Pick another market": {"zh": "选择其他市场", "fr": "Choisir un autre marché", "ar": "اختر سوقًا آخر", "ru": "Выбрать другой рынок", "ko": "다른 마켓 선택"},
    "**You have open {coin} orders** · {network}": {
        "zh": "**你有 {coin} 挂单** · {network}", "fr": "**Vous avez des ordres {coin} ouverts** · {network}", "ar": "**لديك أوامر {coin} مفتوحة** · {network}",
        "ru": "**У вас есть открытые ордера {coin}** · {network}", "ko": "**미체결 {coin} 주문이 있습니다** · {network}"},
    "Orders on Nado  **{count}**": {
        "zh": "Nado 上的订单  **{count}**", "fr": "Ordres sur Nado  **{count}**", "ar": "الأوامر على Nado  **{count}**", "ru": "Ордера на Nado  **{count}**",
        "ko": "Nado 주문  **{count}**"},
    "If one of them fills, it changes what the bot holds. Nothing was started. Cancel them first, or pick another market.": {
        "zh": "其中任何一个成交，都会改变机器人的仓位。没有启动任何机器人。请先撤销，或选择其他市场。",
        "fr": "Si l'un d'eux s'exécute, il change ce que le bot détient. Rien n'a démarré. Annulez-les d'abord, ou choisissez un autre marché.",
        "ar": "إذا نُفّذ أحدها يتغير ما يحتفظ به البوت. لم يبدأ شيء. ألغها أولًا أو اختر سوقًا آخر.",
        "ru": "Если один из них исполнится, позиция бота изменится. Ничего не запущено. Сначала отмените их или выберите другой рынок.",
        "ko": "그중 하나라도 체결되면 봇의 보유량이 바뀝니다. 아무것도 시작하지 않았습니다. 먼저 취소하거나 다른 마켓을 선택하세요."},
    "See my orders": {"zh": "查看我的订单", "fr": "Voir mes ordres", "ar": "عرض أوامري", "ru": "Мои ордера", "ko": "내 주문 보기"},
    "**{leverage} is too much for this stop loss** · {network}": {
        "zh": "**{leverage} 对这个止损来说太高** · {network}", "fr": "**{leverage}, c'est trop pour ce stop loss** · {network}",
        "ar": "**الرافعة {leverage} أعلى مما يسمح به وقف الخسارة هذا** · {network}", "ru": "**{leverage} — слишком много для этого стоп-лосса** · {network}",
        "ko": "**{leverage}는 이 손절에 너무 높습니다** · {network}"},
    "**{leverage} needs a stop loss** · {network}": {
        "zh": "**{leverage} 需要止损** · {network}", "fr": "**{leverage} demande un stop loss** · {network}", "ar": "**الرافعة {leverage} تحتاج إلى وقف خسارة** · {network}",
        "ru": "**Для {leverage} нужен стоп-лосс** · {network}", "ko": "**{leverage}에는 손절이 필요합니다** · {network}"},
    "Works at  **{leverage}** or less": {
        "zh": "可用杠杆  **{leverage}** 或更低", "fr": "Possible à  **{leverage}** ou moins", "ar": "يعمل عند  **{leverage}** أو أقل",
        "ru": "Подходит  **{leverage}** или меньше", "ko": "가능한 레버리지  **{leverage}** 이하"},
    "Or with a stop loss of  **{percent}** or less": {
        "zh": "或止损设为  **{percent}** 或更小", "fr": "Ou avec un stop loss de  **{percent}** ou moins", "ar": "أو بوقف خسارة  **{percent}** أو أقل",
        "ru": "Или со стоп-лоссом  **{percent}** или меньше", "ko": "또는 손절  **{percent}** 이하"},
    "At {leverage}, Nado could liquidate the position before the bot closes it. Nothing was started.": {
        "zh": "{leverage} 时，Nado 可能在机器人平仓之前就强平。没有启动任何机器人。",
        "fr": "À {leverage}, Nado pourrait liquider la position avant que le bot la ferme. Rien n'a démarré.",
        "ar": "برافعة {leverage} قد يصفّي Nado المركز قبل أن يغلقه البوت. لم يبدأ شيء.",
        "ru": "С плечом {leverage} Nado может ликвидировать позицию раньше, чем бот её закроет. Ничего не запущено.",
        "ko": "{leverage}에서는 봇이 닫기 전에 Nado가 포지션을 청산할 수 있습니다. 아무것도 시작하지 않았습니다."},
    "Use {leverage}": {"zh": "使用 {leverage}", "fr": "Utiliser {leverage}", "ar": "استخدم {leverage}", "ru": "Взять {leverage}", "ko": "{leverage} 사용"},
    "**Fees alone would reach this stop loss** · {network}": {
        "zh": "**光是手续费就会触及这个止损** · {network}", "fr": "**Les frais seuls atteindraient ce stop loss** · {network}",
        "ar": "**الرسوم وحدها تبلغ وقف الخسارة هذا** · {network}", "ru": "**Одни комиссии достигнут этого стоп-лосса** · {network}",
        "ko": "**수수료만으로 이 손절에 닿습니다** · {network}"},
    "Your stop loss  **{loss}**": {
        "zh": "你的止损  **{loss}**", "fr": "Votre stop loss  **{loss}**", "ar": "وقف الخسارة لديك  **{loss}**", "ru": "Ваш стоп-лосс  **{loss}**", "ko": "내 손절  **{loss}**"},
    "Fees of the first order, in and out  about **{cost}**": {
        "zh": "首个订单开平手续费  约 **{cost}**", "fr": "Frais du premier ordre, aller-retour  environ **{cost}**",
        "ar": "رسوم الأمر الأول، فتحًا وإغلاقًا  نحو **{cost}**", "ru": "Комиссии первого ордера, вход и выход  около **{cost}**",
        "ko": "첫 주문을 열고 닫는 수수료  약 **{cost}**"},
    "The bot would stop before the price moved. Nothing was started.": {
        "zh": "价格还没动，机器人就会停止。没有启动任何机器人。", "fr": "Le bot s'arrêterait avant que le prix bouge. Rien n'a démarré.",
        "ar": "سيتوقف البوت قبل أن يتحرك السعر. لم يبدأ شيء.", "ru": "Бот остановился бы ещё до движения цены. Ничего не запущено.",
        "ko": "가격이 움직이기도 전에 봇이 멈춥니다. 아무것도 시작하지 않았습니다."},
    "Use a {percent} stop loss": {
        "zh": "使用 {percent} 止损", "fr": "Mettre un stop loss de {percent}", "ar": "استخدم وقف خسارة {percent}", "ru": "Поставить стоп-лосс {percent}",
        "ko": "손절 {percent} 사용"},
    "**Reverse Grid cannot run on {coin}** · {network}": {
        "zh": "**Reverse Grid 无法在 {coin} 上运行** · {network}", "fr": "**Reverse Grid ne peut pas tourner sur {coin}** · {network}",
        "ar": "**لا يعمل Reverse Grid على {coin}** · {network}", "ru": "**Reverse Grid не работает на {coin}** · {network}",
        "ko": "**Reverse Grid는 {coin}에서 실행할 수 없습니다** · {network}"},
    "It is built from trigger orders, and Nado takes none on this market. Nothing was started.": {
        "zh": "它依靠触发单运行，而 Nado 在该市场不接受触发单。没有启动任何机器人。",
        "fr": "Il repose sur des ordres à déclenchement, et Nado n'en accepte pas sur ce marché. Rien n'a démarré.",
        "ar": "يعتمد على أوامر التفعيل، ولا يقبلها Nado في هذا السوق. لم يبدأ شيء.",
        "ru": "Он построен на триггерных ордерах, а Nado не принимает их на этом рынке. Ничего не запущено.",
        "ko": "트리거 주문으로 작동하는데, Nado가 이 마켓에서는 받지 않습니다. 아무것도 시작하지 않았습니다."},
    "Use Grid": {"zh": "使用 Grid", "fr": "Utiliser Grid", "ar": "استخدم Grid", "ru": "Выбрать Grid", "ko": "Grid 사용"},
    "All modes now use one set of numbers. We kept your last ones. Please check them.": {
        "zh": "所有模式现在共用一套数字。我们保留了你最近使用的数字。请检查。",
        "fr": "Tous les modes utilisent maintenant les mêmes chiffres. Nous avons gardé vos derniers. Vérifiez-les.",
        "ar": "تستخدم كل الأوضاع الآن مجموعة أرقام واحدة. احتفظنا بآخر أرقامك. يُرجى مراجعتها.",
        "ru": "Теперь у всех режимов общие числа. Мы сохранили ваши последние. Проверьте их.",
        "ko": "이제 모든 모드가 하나의 설정값을 함께 씁니다. 마지막 값을 그대로 두었습니다. 확인하세요."},
    "**{value}** is outside the range, so nothing was changed.": {
        "zh": "**{value}** 超出范围，因此没有更改。",
        "fr": "**{value}** est hors limites, donc rien n'a changé.",
        "ar": "**{value}** خارج النطاق، لذلك لم يتغيّر شيء.",
        "ru": "**{value}** вне допустимого диапазона, поэтому ничего не изменено.",
        "ko": "**{value}**은(는) 범위를 벗어나 아무것도 바꾸지 않았습니다."},
    "Nado does not list {coin} on {network}. Pick another coin.": {
        "zh": "Nado 在 {network} 上没有 {coin}。请选择其他币种。",
        "fr": "Nado ne propose pas {coin} sur {network}. Choisissez une autre crypto.",
        "ar": "لا تدرج \u2068Nado\u2069 عملة {coin} على {network}. اختر عملة أخرى.",
        "ru": "На Nado нет {coin} в сети {network}. Выберите другую монету.",
        "ko": "Nado의 {network}에는 {coin}이(가) 없습니다. 다른 코인을 선택하세요."},
    "**Your setup could not be read**": {
        "zh": "**无法读取你的设置**",
        "fr": "**Vos réglages n'ont pas pu être lus**",
        "ar": "**تعذّرت قراءة إعداداتك**",
        "ru": "**Не удалось прочитать ваши настройки**",
        "ko": "**설정을 읽지 못했습니다**"},
    "Nothing was changed or started. Try again.": {
        "zh": "没有更改设置，也没有启动机器人。请重试。",
        "fr": "Rien n'a été modifié ni démarré. Réessayez.",
        "ar": "لم يتغيّر شيء ولم يبدأ شيء. حاول مرة أخرى.",
        "ru": "Ничего не изменено и не запущено. Попробуйте ещё раз.",
        "ko": "변경되거나 시작된 것이 없습니다. 다시 시도하세요."},
    "**Your account could not be read** · {network}": {
        "zh": "**无法读取你的账户** · {network}", "fr": "**Votre compte n'a pas pu être lu** · {network}", "ar": "**تعذّرت قراءة حسابك** · {network}",
        "ru": "**Не удалось получить данные вашего счёта** · {network}", "ko": "**계정을 읽지 못했습니다** · {network}"},
    "Without your balance, positions and orders the bot cannot start safely. Nothing was started.": {
        "zh": "读不到余额、仓位和订单，机器人就不能安全启动。没有启动任何机器人。",
        "fr": "Sans votre solde, vos positions et vos ordres, le bot ne peut pas démarrer sans risque. Rien n'a démarré.",
        "ar": "بدون رصيدك ومراكزك وأوامرك لا يمكن بدء البوت بأمان. لم يبدأ شيء.",
        "ru": "Без баланса, позиций и ордеров бот не может безопасно запуститься. Ничего не запущено.",
        "ko": "잔액, 포지션, 주문을 확인할 수 없으면 봇을 안전하게 시작할 수 없습니다. 아무것도 시작하지 않았습니다."},
}
