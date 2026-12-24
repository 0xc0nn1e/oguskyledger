"""國家名：全系統唯一嘅對照表同判斷規則（純 stdlib，冇 DB、冇 Django，src/ script 同 Django 都 import 得）。

- 顯示／儲存一律用繁體中文（香港慣用寫法）；唔識嘅值原樣交返，永遠唔會整走資料。
- 一架機嘅國家點決定睇 `resolve()`：登記號前綴指明嘅地區（香港、澳門、百慕達、開曼群島…，
  佢哋同母國共用 ICAO 區段）> 現有嘅中文值 > 接收機頁面報嘅國家 > ICAO 24-bit 位址區段
  （區段淨係喺有登記號嘅時候先用）。
- 區段表同英文名由 VRS standing-data（CC0，https://github.com/vradarserver/standing-data）
  commit a914e9a 產生；重新產生用 `src/gen_country_names.py`。中文名係人手寫嘅，VRS 加咗新地區
  就要喺 COUNTRIES 補中文名先產生得到。

以前嘅做法：browser_bulk_backfill.py 將接收機頁面嘅英文國家名照抄入 DB、淨係譯 14 個，仲會冚走
已有嘅中文值 —— 結果 registry 有 1,113 行、pass 有 14,670 行係英文國家名。新機第一次見（未有登記）
嗰陣點估國家冇變，仲係 enrich_registry.py 嗰 7 個區段。
"""

import re

UNKNOWN = '未知'

# --- 以下兩個表由 gen_country_names.py 產生（VRS standing-data，CC0），唔好人手改 ---
# ISO2 → (VRS 英文名, 繁體中文名)
COUNTRIES = {
    'AD': ('Andorra', '安道爾'),
    'AE': ('United Arab Emirates', '阿聯酋'),
    'AF': ('Afghanistan', '阿富汗'),
    'AG': ('Antigua and Barbuda', '安提瓜和巴布達'),
    'AL': ('Albania', '阿爾巴尼亞'),
    'AM': ('Armenia', '亞美尼亞'),
    'AO': ('Angola', '安哥拉'),
    'AR': ('Argentina', '阿根廷'),
    'AT': ('Austria', '奧地利'),
    'AU': ('Australia', '澳洲'),
    'AW': ('Aruba', '阿魯巴'),
    'AZ': ('Azerbaijan', '阿塞拜疆'),
    'BA': ('Bosnia and Herzegovina', '波斯尼亞'),
    'BB': ('Barbados', '巴巴多斯'),
    'BD': ('Bangladesh', '孟加拉'),
    'BE': ('Belgium', '比利時'),
    'BF': ('Burkina Faso', '布基納法索'),
    'BG': ('Bulgaria', '保加利亞'),
    'BH': ('Bahrain', '巴林'),
    'BI': ('Burundi', '布隆迪'),
    'BJ': ('Benin', '貝寧'),
    'BM': ('Bermuda', '百慕達'),
    'BN': ('Brunei', '汶萊'),
    'BO': ('Bolivia', '玻利維亞'),
    'BR': ('Brazil', '巴西'),
    'BS': ('Bahamas', '巴哈馬'),
    'BT': ('Bhutan', '不丹'),
    'BW': ('Botswana', '博茨瓦納'),
    'BY': ('Belarus', '白俄羅斯'),
    'BZ': ('Belize', '伯利茲'),
    'CA': ('Canada', '加拿大'),
    'CD': ('Congo (Kinshasa)', '剛果民主共和國'),
    'CF': ('Central African Republic', '中非共和國'),
    'CG': ('Congo (Brazzaville)', '剛果共和國'),
    'CH': ('Switzerland', '瑞士'),
    'CI': ("Côte d'Ivoire", '科特迪瓦'),
    'CK': ('Cook Islands', '庫克群島'),
    'CL': ('Chile', '智利'),
    'CM': ('Cameroon', '喀麥隆'),
    'CN': ('China', '中國'),
    'CO': ('Colombia', '哥倫比亞'),
    'CR': ('Costa Rica', '哥斯達黎加'),
    'CU': ('Cuba', '古巴'),
    'CV': ('Cape Verde', '佛得角'),
    'CY': ('Cyprus', '塞浦路斯'),
    'CZ': ('Czech Republic', '捷克'),
    'DE': ('Germany', '德國'),
    'DJ': ('Djibouti', '吉布提'),
    'DK': ('Denmark', '丹麥'),
    'DM': ('Dominica', '多米尼克'),
    'DO': ('Dominican Republic', '多明尼加'),
    'DZ': ('Algeria', '阿爾及利亞'),
    'EC': ('Ecuador', '厄瓜多爾'),
    'EE': ('Estonia', '愛沙尼亞'),
    'EG': ('Egypt', '埃及'),
    'ER': ('Eritrea', '厄立特里亞'),
    'ES': ('Spain', '西班牙'),
    'ET': ('Ethiopia', '埃塞俄比亞'),
    'FI': ('Finland', '芬蘭'),
    'FJ': ('Fiji', '斐濟'),
    'FK': ('Falkland Islands', '福克蘭群島'),
    'FM': ('Micronesia', '密克羅尼西亞'),
    'FR': ('France', '法國'),
    'GA': ('Gabon', '加蓬'),
    'GB': ('United Kingdom', '英國'),
    'GD': ('Grenada', '格林納達'),
    'GE': ('Georgia', '格魯吉亞'),
    'GG': ('Guernsey', '根西島'),
    'GH': ('Ghana', '加納'),
    'GM': ('Gambia', '岡比亞'),
    'GN': ('Guinea', '幾內亞'),
    'GQ': ('Equatorial Guinea', '赤道幾內亞'),
    'GR': ('Greece', '希臘'),
    'GT': ('Guatemala', '危地馬拉'),
    'GW': ('Guinea-Bissau', '幾內亞比紹'),
    'GY': ('Guyana', '圭亞那'),
    'HK': ('Hong Kong', '香港'),
    'HN': ('Honduras', '洪都拉斯'),
    'HR': ('Croatia', '克羅地亞'),
    'HT': ('Haiti', '海地'),
    'HU': ('Hungary', '匈牙利'),
    'ID': ('Indonesia', '印尼'),
    'IE': ('Ireland', '愛爾蘭'),
    'IL': ('Israel', '以色列'),
    'IM': ('Isle of Man', '馬恩島'),
    'IN': ('India', '印度'),
    'IQ': ('Iraq', '伊拉克'),
    'IR': ('Iran', '伊朗'),
    'IS': ('Iceland', '冰島'),
    'IT': ('Italy', '意大利'),
    'JM': ('Jamaica', '牙買加'),
    'JO': ('Jordan', '約旦'),
    'JP': ('Japan', '日本'),
    'KE': ('Kenya', '肯尼亞'),
    'KG': ('Kyrgyzstan', '吉爾吉斯'),
    'KH': ('Cambodia', '柬埔寨'),
    'KI': ('Kiribati', '基里巴斯'),
    'KM': ('Comoros', '科摩羅'),
    'KN': ('Saint Kitts and Nevis', '聖基茨和尼維斯'),
    'KP': ('North Korea', '北韓'),
    'KR': ('South Korea', '韓國'),
    'KW': ('Kuwait', '科威特'),
    'KY': ('Cayman Islands', '開曼群島'),
    'KZ': ('Kazakhstan', '哈薩克'),
    'LA': ('Laos', '老撾'),
    'LB': ('Lebanon', '黎巴嫩'),
    'LC': ('Saint Lucia', '聖盧西亞'),
    'LK': ('Sri Lanka', '斯里蘭卡'),
    'LR': ('Liberia', '利比里亞'),
    'LS': ('Lesotho', '萊索托'),
    'LT': ('Lithuania', '立陶宛'),
    'LU': ('Luxembourg', '盧森堡'),
    'LV': ('Latvia', '拉脫維亞'),
    'LY': ('Libya', '利比亞'),
    'MA': ('Morocco', '摩洛哥'),
    'MC': ('Monaco', '摩納哥'),
    'MD': ('Moldova', '摩爾多瓦'),
    'ME': ('Montenegro', '黑山'),
    'MG': ('Madagascar', '馬達加斯加'),
    'MH': ('Marshall Islands', '馬紹爾群島'),
    'MK': ('Macedonia', '北馬其頓'),
    'ML': ('Mali', '馬里'),
    'MM': ('Myanmar', '緬甸'),
    'MN': ('Mongolia', '蒙古'),
    'MO': ('Macau', '澳門'),
    'MR': ('Mauritania', '毛里塔尼亞'),
    'MS': ('Montserrat', '蒙特塞拉特'),
    'MT': ('Malta', '馬耳他'),
    'MU': ('Mauritius', '毛里裘斯'),
    'MV': ('Maldives', '馬爾代夫'),
    'MW': ('Malawi', '馬拉維'),
    'MX': ('Mexico', '墨西哥'),
    'MY': ('Malaysia', '馬來西亞'),
    'MZ': ('Mozambique', '莫桑比克'),
    'NA': ('Namibia', '納米比亞'),
    'NE': ('Niger', '尼日爾'),
    'NG': ('Nigeria', '尼日利亞'),
    'NI': ('Nicaragua', '尼加拉瓜'),
    'NL': ('Netherlands', '荷蘭'),
    'NO': ('Norway', '挪威'),
    'NP': ('Nepal', '尼泊爾'),
    'NR': ('Nauru', '瑙魯'),
    'NZ': ('New Zealand', '新西蘭'),
    'OM': ('Oman', '阿曼'),
    'PA': ('Panama', '巴拿馬'),
    'PE': ('Perú', '秘魯'),
    'PG': ('Papua New Guinea', '巴布亞新幾內亞'),
    'PH': ('Philippines', '菲律賓'),
    'PK': ('Pakistan', '巴基斯坦'),
    'PL': ('Poland', '波蘭'),
    'PT': ('Portugal', '葡萄牙'),
    'PW': ('Palau', '帛琉'),
    'PY': ('Paraguay', '巴拉圭'),
    'QA': ('Qatar', '卡塔爾'),
    'RO': ('Romania', '羅馬尼亞'),
    'RS': ('Serbia', '塞爾維亞'),
    'RU': ('Russia', '俄羅斯'),
    'RW': ('Rwanda', '盧旺達'),
    'SA': ('Saudi Arabia', '沙特阿拉伯'),
    'SB': ('Solomon Islands', '所羅門群島'),
    'SC': ('Seychelles', '塞舌爾'),
    'SD': ('Sudan', '蘇丹'),
    'SE': ('Sweden', '瑞典'),
    'SG': ('Singapore', '新加坡'),
    'SI': ('Slovenia', '斯洛文尼亞'),
    'SK': ('Slovakia', '斯洛伐克'),
    'SL': ('Sierra Leone', '塞拉利昂'),
    'SM': ('San Marino', '聖馬力諾'),
    'SN': ('Senegal', '塞內加爾'),
    'SO': ('Somalia', '索馬里'),
    'SR': ('Suriname', '蘇里南'),
    'SS': ('South Sudan', '南蘇丹'),
    'ST': ('São Tomé and Principe', '聖多美和普林西比'),
    'SV': ('El Salvador', '薩爾瓦多'),
    'SY': ('Syria', '敘利亞'),
    'SZ': ('Swaziland', '斯威士蘭'),
    'TC': ('Turks and Caicos Islands', '特克斯和凱科斯群島'),
    'TD': ('Chad', '乍得'),
    'TG': ('Togo', '多哥'),
    'TH': ('Thailand', '泰國'),
    'TJ': ('Tajikistan', '塔吉克'),
    'TL': ('Timor-Leste', '東帝汶'),
    'TM': ('Turkmenistan', '土庫曼'),
    'TN': ('Tunisia', '突尼西亞'),
    'TO': ('Tonga', '湯加'),
    'TR': ('Turkey', '土耳其'),
    'TT': ('Trinidad and Tobago', '千里達和多巴哥'),
    'TV': ('Tuvalu', '圖瓦盧'),
    'TW': ('Taiwan', '台灣'),
    'TZ': ('Tanzania', '坦桑尼亞'),
    'UA': ('Ukraine', '烏克蘭'),
    'UG': ('Uganda', '烏干達'),
    'US': ('United States', '美國'),
    'UY': ('Uruguay', '烏拉圭'),
    'UZ': ('Uzbekistan', '烏茲別克'),
    'VC': ('Saint Vincent and the Grenadines', '聖文森特和格林納丁斯'),
    'VE': ('Venezuela', '委內瑞拉'),
    'VN': ('Viet Nam', '越南'),
    'VU': ('Vanuatu', '瓦努阿圖'),
    'WS': ('Samoa', '薩摩亞'),
    'XB': ('NATO', '北約'),
    'XC': ('Netherlands Antilles', '荷屬安的列斯'),
    'YE': ('Yemen', '也門'),
    'ZA': ('South Africa', '南非'),
    'ZM': ('Zambia', '贊比亞'),
    'ZW': ('Zimbabwe', '津巴布韋'),
}

# ICAO 24-bit 位址區段 (start, end, ISO2)，按範圍由細到大排：第一個包住個位址嘅就係答案
ICAO_BLOCKS = (
    (0x38203B, 0x38203B, 'IT'), (0x4241F4, 0x4241F4, 'FK'), (0x4241F5, 0x4241F5, 'FK'),
    (0x4241F6, 0x4241F6, 'FK'), (0x4241F7, 0x4241F7, 'FK'), (0x4245BA, 0x4245BA, 'MS'),
    (0x43BE5B, 0x43BE5B, 'FK'), (0x477FF1, 0x477FF1, 'XB'), (0x477FF2, 0x477FF2, 'XB'),
    (0x477FF3, 0x477FF3, 'XB'), (0x484074, 0x484074, 'AW'), (0x484080, 0x484080, 'XC'),
    (0x484081, 0x484081, 'XC'), (0x484089, 0x484089, 'XC'), (0x48408B, 0x48408B, 'XC'),
    (0x484090, 0x484090, 'XC'), (0x484094, 0x484094, 'XC'), (0x484095, 0x484095, 'XC'),
    (0x484096, 0x484096, 'XC'), (0x4840A4, 0x4840A4, 'XC'), (0x4840A5, 0x4840A5, 'XC'),
    (0x4840C6, 0x4840C6, 'AW'), (0x4840DE, 0x4840DE, 'AW'), (0x4840EA, 0x4840EA, 'AW'),
    (0x4840FB, 0x4840FB, 'AW'), (0x484107, 0x484107, 'AW'), (0x48410F, 0x48410F, 'XC'),
    (0x484111, 0x484111, 'XC'), (0x484112, 0x484112, 'XC'), (0x484118, 0x484118, 'AW'),
    (0x48411A, 0x48411A, 'AW'), (0x48411B, 0x48411B, 'AW'), (0x48411C, 0x48411C, 'AW'),
    (0x48411D, 0x48411D, 'AW'), (0x48411E, 0x48411E, 'AW'), (0x48411F, 0x48411F, 'AW'),
    (0x484120, 0x484120, 'AW'), (0x484121, 0x484121, 'AW'), (0x484123, 0x484123, 'AW'),
    (0x484124, 0x484124, 'AW'), (0x484126, 0x484126, 'AW'), (0x484127, 0x484127, 'AW'),
    (0x484128, 0x484128, 'AW'), (0x48412A, 0x48412A, 'AW'), (0x48412C, 0x48412C, 'AW'),
    (0x48412E, 0x48412E, 'AW'), (0x48412F, 0x48412F, 'AW'), (0x484334, 0x484334, 'AW'),
    (0x484335, 0x484335, 'AW'), (0x484337, 0x484337, 'AW'), (0x484339, 0x484339, 'AW'),
    (0x48433A, 0x48433A, 'AW'), (0x48433D, 0x48433D, 'AW'), (0x48433E, 0x48433E, 'AW'),
    (0x484340, 0x484340, 'AW'), (0x484344, 0x484344, 'AW'), (0x484346, 0x484346, 'AW'),
    (0x48434B, 0x48434B, 'AW'), (0x48434C, 0x48434C, 'AW'), (0x48434E, 0x48434E, 'AW'),
    (0x48434F, 0x48434F, 'AW'), (0x484350, 0x484350, 'AW'), (0x484351, 0x484351, 'AW'),
    (0x484352, 0x484352, 'AW'), (0x484353, 0x484353, 'AW'), (0x484354, 0x484354, 'AW'),
    (0x484355, 0x484355, 'AW'), (0x484356, 0x484356, 'AW'), (0x484358, 0x484358, 'AW'),
    (0x484359, 0x484359, 'AW'), (0x48435B, 0x48435B, 'AW'), (0x48435C, 0x48435C, 'AW'),
    (0x48435D, 0x48435D, 'AW'), (0x48435E, 0x48435E, 'AW'), (0x48435F, 0x48435F, 'AW'),
    (0x484360, 0x484360, 'AW'), (0x484361, 0x484361, 'AW'), (0x484362, 0x484362, 'AW'),
    (0x484363, 0x484363, 'AW'), (0x48448C, 0x48448C, 'AW'), (0x48448D, 0x48448D, 'AW'),
    (0x48448E, 0x48448E, 'AW'), (0x48448F, 0x48448F, 'AW'), (0x484490, 0x484490, 'AW'),
    (0x484491, 0x484491, 'AW'), (0x484492, 0x484492, 'AW'), (0x484493, 0x484493, 'AW'),
    (0x484494, 0x484494, 'AW'), (0x484495, 0x484495, 'AW'), (0x484496, 0x484496, 'AW'),
    (0x484499, 0x484499, 'AW'), (0x48449B, 0x48449B, 'AW'), (0x48449C, 0x48449C, 'AW'),
    (0x48449D, 0x48449D, 'AW'), (0x4844A0, 0x4844A0, 'AW'), (0x4844A1, 0x4844A1, 'AW'),
    (0x4844A3, 0x4844A3, 'AW'), (0x4844A4, 0x4844A4, 'AW'), (0x4844A5, 0x4844A5, 'AW'),
    (0x4844A6, 0x4844A6, 'AW'), (0x4844A8, 0x4844A8, 'AW'), (0x4844A9, 0x4844A9, 'AW'),
    (0x4844AA, 0x4844AA, 'AW'), (0x4844AB, 0x4844AB, 'AW'), (0x4844AC, 0x4844AC, 'AW'),
    (0x4844AD, 0x4844AD, 'AW'), (0x4844AE, 0x4844AE, 'AW'), (0x4844AF, 0x4844AF, 'AW'),
    (0x4844B1, 0x4844B1, 'AW'), (0x4844B2, 0x4844B2, 'AW'), (0x4844B3, 0x4844B3, 'AW'),
    (0x4844B4, 0x4844B4, 'AW'), (0x4844B6, 0x4844B6, 'AW'), (0x4844B7, 0x4844B7, 'AW'),
    (0x4844B8, 0x4844B8, 'AW'), (0x4844BA, 0x4844BA, 'AW'), (0x4844BB, 0x4844BB, 'AW'),
    (0x4844BC, 0x4844BC, 'AW'), (0x4951B4, 0x4951B4, 'BE'), (0x7800CB, 0x7800CB, 'MO'),
    (0x780108, 0x780108, 'MO'), (0x780240, 0x780240, 'HK'), (0x780241, 0x780241, 'HK'),
    (0x780242, 0x780242, 'HK'), (0x780243, 0x780243, 'HK'), (0x7802BA, 0x7802BA, 'MO'),
    (0x7802BC, 0x7802BC, 'MO'), (0x7802C4, 0x7802C4, 'MO'), (0x780336, 0x780336, 'MO'),
    (0x780337, 0x780337, 'MO'), (0x780418, 0x780418, 'MO'), (0x780419, 0x780419, 'MO'),
    (0x78041A, 0x78041A, 'MO'), (0x78041B, 0x78041B, 'MO'), (0x78041C, 0x78041C, 'MO'),
    (0x780423, 0x780423, 'MO'), (0x780424, 0x780424, 'MO'), (0x780425, 0x780425, 'MO'),
    (0x780426, 0x780426, 'MO'), (0x780427, 0x780427, 'MO'), (0x780430, 0x780430, 'MO'),
    (0x780494, 0x780494, 'MO'), (0x43E716, 0x43E717, 'IM'), (0x43EAFE, 0x43EAFF, 'GG'),
    (0x43EB60, 0x43EB61, 'GG'), (0x780A00, 0x780A01, 'CN'), (0x400088, 0x40008B, 'KY'),
    (0x424130, 0x424133, 'BM'), (0x424134, 0x424137, 'KY'), (0x400080, 0x400087, 'KY'),
    (0x4000D0, 0x4000D7, 'KY'), (0x424138, 0x42413F, 'KY'), (0x4248D8, 0x4248DF, 'BM'),
    (0x43E718, 0x43E71F, 'IM'), (0x780338, 0x78033F, 'MO'), (0x780340, 0x780347, 'MO'),
    (0x4000C0, 0x4000CF, 'KY'), (0x424120, 0x42412F, 'BM'), (0x4241E0, 0x4241EF, 'KY'),
    (0x424230, 0x42423F, 'BM'), (0x424A00, 0x424A0F, 'BM'), (0x424100, 0x42411F, 'BM'),
    (0x424180, 0x42419F, 'KY'), (0x4241A0, 0x4241BF, 'KY'), (0x4241C0, 0x4241DF, 'KY'),
    (0x424600, 0x42461F, 'BM'), (0x4248E0, 0x4248FF, 'BM'), (0x43BE80, 0x43BE9F, 'BM'),
    (0x43E720, 0x43E73F, 'IM'), (0x43EB40, 0x43EB5F, 'GG'), (0x4D03C0, 0x4D03DF, 'XB'),
    (0x780100, 0x78011F, 'CN'), (0x400040, 0x40007F, 'KY'), (0x400180, 0x4001BF, 'BM'),
    (0x4001C0, 0x4001FF, 'KY'), (0x424140, 0x42417F, 'KY'), (0x424240, 0x42427F, 'BM'),
    (0x43E740, 0x43E77F, 'IM'), (0x43EB00, 0x43EB3F, 'GG'), (0x780200, 0x78023F, 'HK'),
    (0x780A00, 0x780A3F, 'HK'), (0x780A40, 0x780A7F, 'HK'), (0x400080, 0x4000FF, 'BM'),
    (0x400100, 0x40017F, 'BM'), (0x424280, 0x4242FF, 'BM'), (0x43E780, 0x43E7FF, 'IM'),
    (0x424000, 0x4240FF, 'BM'), (0x424500, 0x4245FF, 'BM'), (0x424900, 0x4249FF, 'BM'),
    (0x43EA00, 0x43EAFF, 'IM'), (0x780100, 0x7801FF, 'HK'), (0x43E800, 0x43E9FF, 'IM'),
    (0x004000, 0x0043FF, 'ZW'), (0x030000, 0x0303FF, 'BW'), (0x035000, 0x0353FF, 'KM'),
    (0x048000, 0x0483FF, 'GW'), (0x04A000, 0x04A3FF, 'LS'), (0x05A000, 0x05A3FF, 'MV'),
    (0x05E000, 0x05E3FF, 'MR'), (0x060000, 0x0603FF, 'MU'), (0x06A000, 0x06A3FF, 'QA'),
    (0x074000, 0x0743FF, 'SC'), (0x076000, 0x0763FF, 'SL'), (0x07A000, 0x07A3FF, 'SZ'),
    (0x094000, 0x0943FF, 'BJ'), (0x096000, 0x0963FF, 'CV'), (0x098000, 0x0983FF, 'DJ'),
    (0x09E000, 0x09E3FF, 'ST'), (0x0AA000, 0x0AA3FF, 'BB'), (0x0AB000, 0x0AB3FF, 'BZ'),
    (0x0BC000, 0x0BC3FF, 'VC'), (0x0CA000, 0x0CA3FF, 'AG'), (0x0CC000, 0x0CC3FF, 'GD'),
    (0x201000, 0x2013FF, 'NA'), (0x202000, 0x2023FF, 'ER'), (0x4C8000, 0x4C83FF, 'CY'),
    (0x4D0000, 0x4D03FF, 'LU'), (0x4D4000, 0x4D43FF, 'MC'), (0x501000, 0x5013FF, 'AL'),
    (0x501C00, 0x501FFF, 'HR'), (0x502C00, 0x502FFF, 'LV'), (0x503C00, 0x503FFF, 'LT'),
    (0x504C00, 0x504FFF, 'MD'), (0x505C00, 0x505FFF, 'SK'), (0x506C00, 0x506FFF, 'SI'),
    (0x507C00, 0x507FFF, 'UZ'), (0x510000, 0x5103FF, 'BY'), (0x511000, 0x5113FF, 'EE'),
    (0x512000, 0x5123FF, 'MK'), (0x513000, 0x5133FF, 'BA'), (0x514000, 0x5143FF, 'GE'),
    (0x515000, 0x5153FF, 'TJ'), (0x516000, 0x5163FF, 'ME'), (0x600000, 0x6003FF, 'AM'),
    (0x600800, 0x600BFF, 'AZ'), (0x601000, 0x6013FF, 'KG'), (0x601800, 0x601BFF, 'TM'),
    (0x680000, 0x6803FF, 'BT'), (0x681000, 0x6813FF, 'FM'), (0x683000, 0x6833FF, 'KZ'),
    (0x684000, 0x6843FF, 'PW'), (0x70C000, 0x70C3FF, 'OM'), (0x895000, 0x8953FF, 'BN'),
    (0x897000, 0x8973FF, 'SB'), (0x899000, 0x8993FF, 'TW'), (0x900000, 0x9003FF, 'MH'),
    (0x901000, 0x9013FF, 'CK'), (0x902000, 0x9023FF, 'WS'), (0xC8A000, 0xC8A3FF, 'NR'),
    (0xC8C000, 0xC8C3FF, 'LC'), (0xC8D000, 0xC8D3FF, 'TO'), (0xC8E000, 0xC8E3FF, 'KI'),
    (0xC90000, 0xC903FF, 'VU'), (0x500000, 0x5004FF, 'SM'), (0x682000, 0x6824FF, 'MN'),
    (0x006000, 0x006FFF, 'MZ'), (0x032000, 0x032FFF, 'BI'), (0x034000, 0x034FFF, 'CM'),
    (0x036000, 0x036FFF, 'CG'), (0x038000, 0x038FFF, 'CI'), (0x03E000, 0x03EFFF, 'GA'),
    (0x040000, 0x040FFF, 'ET'), (0x042000, 0x042FFF, 'GQ'), (0x044000, 0x044FFF, 'GH'),
    (0x046000, 0x046FFF, 'GN'), (0x04C000, 0x04CFFF, 'KE'), (0x050000, 0x050FFF, 'LR'),
    (0x054000, 0x054FFF, 'MG'), (0x058000, 0x058FFF, 'MW'), (0x05C000, 0x05CFFF, 'ML'),
    (0x062000, 0x062FFF, 'NE'), (0x064000, 0x064FFF, 'NG'), (0x068000, 0x068FFF, 'UG'),
    (0x06C000, 0x06CFFF, 'CF'), (0x06E000, 0x06EFFF, 'RW'), (0x070000, 0x070FFF, 'SN'),
    (0x078000, 0x078FFF, 'SO'), (0x07C000, 0x07CFFF, 'SD'), (0x080000, 0x080FFF, 'TZ'),
    (0x084000, 0x084FFF, 'TD'), (0x088000, 0x088FFF, 'TG'), (0x08A000, 0x08AFFF, 'ZM'),
    (0x08C000, 0x08CFFF, 'CD'), (0x090000, 0x090FFF, 'AO'), (0x09A000, 0x09AFFF, 'GM'),
    (0x09C000, 0x09CFFF, 'BF'), (0x0A8000, 0x0A8FFF, 'BS'), (0x0AC000, 0x0ACFFF, 'CO'),
    (0x0AE000, 0x0AEFFF, 'CR'), (0x0B0000, 0x0B0FFF, 'CU'), (0x0B2000, 0x0B2FFF, 'SV'),
    (0x0B4000, 0x0B4FFF, 'GT'), (0x0B6000, 0x0B6FFF, 'GY'), (0x0B8000, 0x0B8FFF, 'HT'),
    (0x0BA000, 0x0BAFFF, 'HN'), (0x0BE000, 0x0BEFFF, 'JM'), (0x0C0000, 0x0C0FFF, 'NI'),
    (0x0C2000, 0x0C2FFF, 'PA'), (0x0C4000, 0x0C4FFF, 'DO'), (0x0C6000, 0x0C6FFF, 'TT'),
    (0x0C8000, 0x0C8FFF, 'SR'), (0x4CA000, 0x4CAFFF, 'IE'), (0x4CC000, 0x4CCFFF, 'IS'),
    (0x4D2000, 0x4D2FFF, 'MT'), (0x700000, 0x700FFF, 'AF'), (0x702000, 0x702FFF, 'BD'),
    (0x704000, 0x704FFF, 'MM'), (0x706000, 0x706FFF, 'KW'), (0x708000, 0x708FFF, 'LA'),
    (0x70A000, 0x70AFFF, 'NP'), (0x70E000, 0x70EFFF, 'KH'), (0x789000, 0x789FFF, 'HK'),
    (0x890000, 0x890FFF, 'YE'), (0x894000, 0x894FFF, 'BH'), (0x896000, 0x896FFF, 'AE'),
    (0x898000, 0x898FFF, 'PG'), (0xC88000, 0xC88FFF, 'FJ'), (0xE80000, 0xE80FFF, 'CL'),
    (0xE84000, 0xE84FFF, 'EC'), (0xE88000, 0xE88FFF, 'PY'), (0xE8C000, 0xE8CFFF, 'PE'),
    (0xE90000, 0xE90FFF, 'UY'), (0xE94000, 0xE94FFF, 'BO'), (0x008000, 0x00FFFF, 'ZA'),
    (0x010000, 0x017FFF, 'EG'), (0x018000, 0x01FFFF, 'LY'), (0x020000, 0x027FFF, 'MA'),
    (0x028000, 0x02FFFF, 'TN'), (0x0A0000, 0x0A7FFF, 'DZ'), (0x0D0000, 0x0D7FFF, 'MX'),
    (0x0D8000, 0x0DFFFF, 'VE'), (0x440000, 0x447FFF, 'AT'), (0x448000, 0x44FFFF, 'BE'),
    (0x450000, 0x457FFF, 'BG'), (0x458000, 0x45FFFF, 'DK'), (0x460000, 0x467FFF, 'FI'),
    (0x468000, 0x46FFFF, 'GR'), (0x470000, 0x477FFF, 'HU'), (0x478000, 0x47FFFF, 'NO'),
    (0x480000, 0x487FFF, 'NL'), (0x488000, 0x48FFFF, 'PL'), (0x490000, 0x497FFF, 'PT'),
    (0x498000, 0x49FFFF, 'CZ'), (0x4A0000, 0x4A7FFF, 'RO'), (0x4A8000, 0x4AFFFF, 'SE'),
    (0x4B0000, 0x4B7FFF, 'CH'), (0x4B8000, 0x4BFFFF, 'TR'), (0x4C0000, 0x4C7FFF, 'RS'),
    (0x508000, 0x50FFFF, 'UA'), (0x710000, 0x717FFF, 'SA'), (0x718000, 0x71FFFF, 'KR'),
    (0x720000, 0x727FFF, 'KP'), (0x728000, 0x72FFFF, 'IQ'), (0x730000, 0x737FFF, 'IR'),
    (0x738000, 0x73FFFF, 'IL'), (0x740000, 0x747FFF, 'JO'), (0x748000, 0x74FFFF, 'LB'),
    (0x750000, 0x757FFF, 'MY'), (0x758000, 0x75FFFF, 'PH'), (0x760000, 0x767FFF, 'PK'),
    (0x768000, 0x76FFFF, 'SG'), (0x770000, 0x777FFF, 'LK'), (0x778000, 0x77FFFF, 'SY'),
    (0x880000, 0x887FFF, 'TH'), (0x888000, 0x88FFFF, 'VN'), (0x8A0000, 0x8A7FFF, 'ID'),
    (0xC80000, 0xC87FFF, 'NZ'), (0x300000, 0x33FFFF, 'IT'), (0x340000, 0x37FFFF, 'ES'),
    (0x380000, 0x3BFFFF, 'FR'), (0x3C0000, 0x3FFFFF, 'DE'), (0x400000, 0x43FFFF, 'GB'),
    (0x780000, 0x7BFFFF, 'CN'), (0x7C0000, 0x7FFFFF, 'AU'), (0x800000, 0x83FFFF, 'IN'),
    (0x840000, 0x87FFFF, 'JP'), (0xC00000, 0xC3FFFF, 'CA'), (0xE00000, 0xE3FFFF, 'AR'),
    (0xE40000, 0xE7FFFF, 'BR'), (0x100000, 0x1FFFFF, 'RU'), (0xA00000, 0xAFFFFF, 'US'),
)

# 英文別名（VRS 名以外嘅寫法，包括接收機頁面 tar1090 用嘅）→ ISO2；key 一律細楷
_ALIASES = {
    'vietnam': 'VN', 'russian federation': 'RU', 'republic of korea': 'KR', 'korea': 'KR',
    'korea, republic of': 'KR', 'türkiye': 'TR', 'turkiye': 'TR', 'czechia': 'CZ', 'usa': 'US',
    'united states of america': 'US', 'uk': 'GB', 'great britain': 'GB', 'uae': 'AE', 'macao': 'MO',
    'peru': 'PE', 'ivory coast': 'CI', "cote d'ivoire": 'CI', 'côte d’ivoire': 'CI',
    'north macedonia': 'MK', 'eswatini': 'SZ', 'brunei darussalam': 'BN', 'hong kong sar': 'HK',
    'republic of china': 'TW', 'cabo verde': 'CV', 'dr congo': 'CD',
    'democratic republic of the congo': 'CD', 'republic of the congo': 'CG',
    'micronesia, federated states of': 'FM', 'são tomé and príncipe': 'ST',
    'sao tome and principe': 'ST', 'east timor': 'TL',
}

# 頁面用嚟講「呢個位址冇國家」嘅寫法 → 一律當「未知」；key 一律細楷
_NO_COUNTRY = frozenset({'n/a', 'unknown', 'unassigned', 'icao (special use)', 'icao (temporary)'})

ISO2_ZH = {iso: zh for iso, (_en, zh) in COUNTRIES.items()}
ZH_NAMES = frozenset(ISO2_ZH.values()) | {UNKNOWN}
_EN_ISO2 = {en.lower(): iso for iso, (en, _zh) in COUNTRIES.items()}
_EN_ISO2.update(_ALIASES)

# 登記號前綴 → ISO2：淨係列同母國共用 ICAO 區段（或者區段表唔齊）嘅地區。
# 前綴寫法同 VRS registration-prefixes 一致（B-H/K/L＝香港、B-M＝澳門、VP-B/VQ-B＝百慕達、
# VP-C/VQ-C＝開曼群島、VQ-T＝特克斯和凱科斯群島、M-＝馬恩島、2-＝根西島、P4-＝阿魯巴、
# T7-＝聖馬力諾、JU-＝蒙古）。
# 中國大陸嘅登記號 B- 後面一定係數字開頭，唔會撞香港／澳門嗰幾條。
_REG_RULES = tuple((re.compile(p), iso) for p, iso in (
    (r'^B-[HKL][A-Z]{2}$', 'HK'),
    (r'^B-M[A-Z]{2}$', 'MO'),
    (r'^V[PQ]-B[A-Z]{2}$', 'BM'),
    (r'^V[PQ]-C[A-Z]{2}$', 'KY'),
    (r'^VQ-T[A-Z]{2}$', 'TC'),
    (r'^M-[A-Z]{4}$', 'IM'),
    (r'^2-[A-Z]{4}$', 'GG'),
    (r'^P4-[A-Z0-9]{3,5}$', 'AW'),
    (r'^T7-[A-Z0-9]{3,5}$', 'SM'),
    (r'^JU-[A-Z0-9]{4}$', 'MN'),
))

_HEX_RE = re.compile(r'^[0-9A-Fa-f]{6}$')


def to_zh(name):
    """任何寫法嘅國家名 → 中文名。已經係中文、或者唔識嘅值原樣交返；None / 空字串照交返；
    頁面嘅 `n/a`、`Unassigned` 呢類「冇國家」回「未知」。"""
    if name is None:
        return None
    s = name.strip()
    if not s or s in ZH_NAMES:
        return s
    key = s.lower()
    if key in _NO_COUNTRY:
        return UNKNOWN
    iso = _EN_ISO2.get(key)
    return ISO2_ZH[iso] if iso else s


def is_zh(name):
    """係咪已經係對照表入面嘅中文名（包括「未知」）。"""
    return name in ZH_NAMES


def is_known(name):
    """係咪對照表入面一個真嘅國家／地區中文名（「未知」、空值、英文名都唔算）。"""
    return name in ZH_NAMES and name != UNKNOWN


def is_icao_hex(icao):
    """係咪 6 位 hex 嘅 ICAO 位址（`~` 開頭嘅非 ICAO 位址唔算）。"""
    return isinstance(icao, str) and bool(_HEX_RE.match(icao))


def icao_iso2(icao):
    """ICAO hex → ISO2；唔係 6 位 hex 或者未分配就回 None。"""
    if not is_icao_hex(icao):
        return None
    n = int(icao, 16)
    for start, end, iso in ICAO_BLOCKS:
        if start <= n <= end:
            return iso
    return None


def registration_iso2(registration):
    """登記號前綴指明嘅地區 ISO2；唔屬於 _REG_RULES 嗰幾個地區就回 None。"""
    reg = (registration or '').strip().upper()
    for pattern, iso in _REG_RULES:
        if pattern.match(reg):
            return iso
    return None


def country_for_icao(icao):
    """淨係用 ICAO 區段判斷：回中文國家名，判斷唔到回「未知」。"""
    return ISO2_ZH.get(icao_iso2(icao), UNKNOWN)


def territory_for_registration(registration):
    """登記號前綴指明嘅地區中文名（例如 B-HXX → 香港）；冇就回 None。"""
    iso = registration_iso2(registration)
    return ISO2_ZH[iso] if iso else None


def _has_value(name):
    """有冇講到嘢：空值同「未知」都當冇（to_zh() 已經將 `n/a` 呢類轉咗做「未知」）。"""
    return bool(name) and name != UNKNOWN


def resolve(icao, registration=None, reported=None, existing=None):
    """決定一架機嘅國家（中文名）。寫 aircraft_registry_cache.country 嘅地方都用呢個。

    reported：接收機頁面報嘅國家（英文）；existing：DB 而家嘅值。優先次序：
      1. 登記號前綴指明嘅地區（B-HXX → 香港），就算現有值係母國都改
      2. 現有值（譯成中文）—— 已經有答案就唔郁，費事唔同來源嘅值掉嚟掉去；
         對照表冇嘅中文寫法都照留，唔會俾第二個來源冚走
      3. 接收機頁面報嘅國家（譯成中文）
      4. ICAO 位址區段 —— 淨係喺有登記號嘅時候先用。冇登記嘅多數係亂碼位址，或者 transponder
         設錯位址嘅機（實例：日本國內線嘅機用緊烏干達區段嘅位址），照區段估會標錯國家
    全部都冇就回現有／頁面嘅原值（寧願留低譯唔到嘅英文，都唔好整走資料），再冇先回「未知」。
    """
    territory = territory_for_registration(registration)
    if territory:
        return territory
    current, told = to_zh(existing), to_zh(reported)
    if _has_value(current) and (is_known(current) or not current.isascii()):
        return current
    if is_known(told):
        return told
    if (registration or '').strip():
        by_block = country_for_icao(icao)
        if is_known(by_block):
            return by_block
    for leftover in (current, told):
        if _has_value(leftover):
            return leftover
    return UNKNOWN
