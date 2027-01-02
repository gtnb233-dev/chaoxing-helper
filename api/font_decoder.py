# -*- coding: utf-8 -*-
"""超星加密字体解码模块（合并原 cxsecret_font 与 font_decoder，懒加载字体映射表）。"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sys
import threading
from io import BytesIO
from pathlib import Path
from typing import Dict, IO, Optional, Union

from bs4 import BeautifulSoup
from fontTools.ttLib.tables._g_l_y_f import Glyph, table__g_l_y_f
from fontTools.ttLib.ttFont import TTFont

from api.exceptions import FontDecodeError
from api.logger import logger

KX_RADICALS_TAB = str.maketrans(
    "⼀⼁⼂⼃⼄⼅⼆⼇⼈⼉⼊⼋⼌⼍⼎⼏⼐⼑⼒⼓⼔⼕⼖⼗⼘⼙⼚⼛⼜⼝⼞⼟⼠⼡⼢⼣⼤⼥⼦⼧⼨⼩⼪⼫⼬⼭⼮⼯⼰⼱⼲⼳⼴⼵⼶⼷⼸⼹⼺⼻⼼⼽⼾⼿⽀⽁⽂⽃⽄⽅⽆⽇⽈⽉⽊⽋⽌⽍⽎⽏⽐⽑⽒⽓⽔⽕⽖⽗⽘⽙⽚⽛⽜⽝⽞⽟⽠⽡⽢⽣⽤⽥⽦⽧⽨⽩⽪⽫⽬⽭⽮⽯⽰⽱⽲⽳⽴⽵⽶⽷⽸⽹⽺⽻⽼⽽⽾⽿⾀⾁⾂⾃⾄⾅⾆⾇⾈⾉⾊⾋⾌⾍⾎⾏⾐⾑⾒⾓⾔⾕⾖⾗⾘⾙⾚⾛⾜⾝⾞⾟⾠⾡⾢⾣⾤⾥⾦⾧⾨⾩⾪⾫⾬⾭⾮⾯⾰⾱⾲⾳⾴⾵⾶⾷⾸⾹⾺⾻⾼髙⾽⾾⾿⿀⿁⿂⿃⿄⿅⿆⿇⿈⿉⿊⿋⿌⿍⿎⿏⿐⿑⿒⿓⿔⿕⺠⻬⻩⻢⻜⻅⺟⻓",
    "一丨丶丿乙亅二亠人儿入八冂冖冫几凵刀力勹匕匚匸十卜卩厂厶又口囗土士夂夊夕大女子宀寸小尢尸屮山巛工己巾干幺广廴廾弋弓彐彡彳心戈戶手支攴文斗斤方无日曰月木欠止歹殳毋比毛氏气水火爪父爻爿片牙牛犬玄玉瓜瓦甘生用田疋疒癶白皮皿目矛矢石示禸禾穴立竹米糸缶网羊羽老而耒耳聿肉臣自至臼舌舛舟艮色艸虍虫血行衣襾見角言谷豆豕豸貝赤走足身車辛辰辵邑酉采里金長門阜隶隹雨青非面革韋韭音頁風飛食首香馬骨高高髟鬥鬯鬲鬼魚鳥鹵鹿麥麻黃黍黑黹黽鼎鼓鼠鼻齊齒龍龜龠民齐黄马飞见母长",
)

_DAO_LOCK = threading.Lock()
_FONTHASH_DAO: Optional["FontHashDAO"] = None


def resource_path(relative_path: str) -> str:
    base_path = getattr(sys, "_MEIPASS", None)
    if base_path:
        return os.path.join(base_path, relative_path)
    project_root = Path(__file__).resolve().parents[1]
    cand = project_root / relative_path
    if cand.exists():
        return str(cand)
    return os.path.join(os.path.abspath("."), relative_path)


class FontHashDAO:
    """字体哈希数据访问对象，管理 resource/font_map_table.json。"""

    def __init__(self, file_path: str = "resource/font_map_table.json"):
        self.char_map: Dict[str, str] = {}
        self.hash_map: Dict[str, str] = {}
        full_path = resource_path(file_path)
        try:
            with open(full_path, "r", encoding="utf-8") as fp:
                self.char_map = json.load(fp)
                self.hash_map = {hash_val: char for char, hash_val in self.char_map.items()}
        except (FileNotFoundError, json.JSONDecodeError) as e:
            raise FontDecodeError(f"加载字体映射表失败: {full_path} - {e}") from e

    def find_char(self, font_hash: str) -> Optional[str]:
        return self.hash_map.get(font_hash)

    def find_hash(self, char: str) -> Optional[str]:
        return self.char_map.get(char)


def _get_fonthash_dao() -> FontHashDAO:
    global _FONTHASH_DAO
    if _FONTHASH_DAO is not None:
        return _FONTHASH_DAO
    with _DAO_LOCK:
        if _FONTHASH_DAO is None:
            try:
                _FONTHASH_DAO = FontHashDAO()
            except Exception as e:
                logger.warning(f"初始化字体哈希数据失败 - {e}")
                empty = FontHashDAO.__new__(FontHashDAO)
                empty.char_map = {}
                empty.hash_map = {}
                _FONTHASH_DAO = empty
    return _FONTHASH_DAO


def hash_glyph(glyph: Glyph) -> str:
    if glyph.numberOfContours <= 0:
        return ""
    pos_data = []
    last_index = 0
    for i in range(glyph.numberOfContours):
        end_point = glyph.endPtsOfContours[i]
        for j in range(last_index, end_point + 1):
            x, y = glyph.coordinates[j]
            flag = glyph.flags[j] & 0x01
            pos_data.append(f"{x}{y}{flag}")
        last_index = end_point + 1
    return hashlib.md5("".join(pos_data).encode()).hexdigest()


def font2map(font_data: Union[IO, Path, str]) -> Dict[str, str]:
    font_hashmap: Dict[str, str] = {}
    if isinstance(font_data, str) and font_data.startswith("data:application/font-ttf;charset=utf-8;base64,"):
        try:
            font_data = BytesIO(base64.b64decode(font_data[47:]))
        except Exception as e:
            raise FontDecodeError(f"无法解码Base64字体数据: {e}") from e
    try:
        with TTFont(font_data, lazy=False) as font_file:
            table: table__g_l_y_f = font_file["glyf"]
            for name in table.glyphOrder:
                if name.startswith("uni"):
                    glyph_hash = hash_glyph(table.glyphs[name])
                    if glyph_hash:
                        font_hashmap[name] = glyph_hash
    except Exception as e:
        raise FontDecodeError(f"无法解析字体文件: {e}") from e
    return font_hashmap


def decrypt(dst_fontmap: Dict[str, str], encrypted_text: str) -> str:
    dao = _get_fonthash_dao()
    result = []
    for char in encrypted_text:
        char_code = f"uni{ord(char):X}"
        if char_code in dst_fontmap:
            original_char_code = dao.find_char(dst_fontmap[char_code])
            if original_char_code:
                try:
                    result.append(chr(int(original_char_code[3:], 16)))
                    continue
                except (ValueError, IndexError):
                    pass
        result.append(char)
    return "".join(result).translate(KX_RADICALS_TAB)


class FontDecoder:
    """超星加密字体解码器。"""

    FONT_BASE64_PATTERN = r"base64,([\w\W]+?)\'"
    FONT_DATA_URL_PREFIX = "data:application/font-ttf;charset=utf-8;base64,"

    def __init__(self, html_content: Optional[str] = None):
        self.html_content = html_content
        self.__font_map: Optional[Dict[str, str]] = None
        if html_content:
            self.__init_font_map(html_content)

    def __init_font_map(self, html_content: str) -> None:
        try:
            try:
                soup = BeautifulSoup(html_content, "lxml")
            except (ImportError, LookupError, ValueError) as e:
                logger.trace(f"lxml parser not available, falling back to html.parser: {e}")
                soup = BeautifulSoup(html_content, "html.parser")
            style_tag = soup.find("style", id="cxSecretStyle")
            if not style_tag or not style_tag.text:
                raise FontDecodeError("未找到加密字体样式标签")
            match = re.search(self.FONT_BASE64_PATTERN, style_tag.text)
            if not match:
                raise FontDecodeError("无法从样式标签中提取字体数据")
            self.__font_map = font2map(self.FONT_DATA_URL_PREFIX + match.group(1))
        except Exception as e:
            logger.warning(f"初始化字体映射失败: {e}")
            self.__font_map = None

    def decode(self, target_str: str) -> str:
        if not self.__font_map:
            raise FontDecodeError("字体映射未初始化，无法解码")
        return decrypt(self.__font_map, target_str)

    def set_html_content(self, html_content: str) -> None:
        self.html_content = html_content
        self.__init_font_map(html_content)
