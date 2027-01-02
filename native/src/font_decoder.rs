use std::collections::HashMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

use base64::{engine::general_purpose::STANDARD as BASE64, Engine as _};
use md5::{Digest, Md5};
use regex::Regex;
use scraper::{Html, Selector};

use crate::error::{CxError, CxResult};

const KX_SRC: &str = "⼀⼁⼂⼃⼄⼅⼆⼇⼈⼉⼊⼋⼌⼍⼎⼏⼐⼑⼒⼓⼔⼕⼖⼗⼘⼙⼚⼛⼜⼝⼞⼟⼠⼡⼢⼣⼤⼥⼦⼧⼨⼩⼪⼫⼬⼭⼮⼯⼰⼱⼲⼳⼴⼵⼶⼷⼸⼹⼺⼻⼼⼽⼾⼿⽀⽁⽂⽃⽄⽅⽆⽇⽈⽉⽊⽋⽌⽍⽎⽏⽐⽑⽒⽓⽔⽕⽖⽗⽘⽙⽚⽛⽜⽝⽞⽟⽠⽡⽢⽣⽤⽥⽦⽧⽨⽩⽪⽫⽬⽭⽮⽯⽰⽱⽲⽳⽴⽵⽶⽷⽸⽹⽺⽻⽼⽽⽾⽿⾀⾁⾂⾃⾄⾅⾆⾇⾈⾉⾊⾋⾌⾍⾎⾏⾐⾑⾒⾓⾔⾕⾖⾗⾘⾙⾚⾛⾜⾝⾞⾟⾠⾡⾢⾣⾤⾥⾦⾧⾨⾩⾪⾫⾬⾭⾮⾯⾰⾱⾲⾳⾴⾵⾶⾷⾸⾹⾺⾻⾼髙⾽⾾⾿⿀⿁⿂⿃⿄⿅⿆⿇⿈⿉⿊⿋⿌⿍⿎⿏⿐⿑⿒⿓⿔⿕⺠⻬⻩⻢⻜⻅⺟⻓";
const KX_DST: &str = "一丨丶丿乙亅二亠人儿入八冂冖冫几凵刀力勹匕匚匸十卜卩厂厶又口囗土士夂夊夕大女子宀寸小尢尸屮山巛工己巾干幺广廴廾弋弓彐彡彳心戈戶手支攴文斗斤方无日曰月木欠止歹殳毋比毛氏气水火爪父爻爿片牙牛犬玄玉瓜瓦甘生用田疋疒癶白皮皿目矛矢石示禸禾穴立竹米糸缶网羊羽老而耒耳聿肉臣自至臼舌舛舟艮色艸虍虫血行衣襾見角言谷豆豕豸貝赤走足身車辛辰辵邑酉采里金長門阜隶隹雨青非面革韋韭音頁風飛食首香馬骨高高髟鬥鬯鬲鬼魚鳥鹵鹿麥麻黃黍黑黹黽鼎鼓鼠鼻齊齒龍龜龠民齐黄马飞见母长";

fn kx_table() -> &'static HashMap<char, char> {
    static TAB: OnceLock<HashMap<char, char>> = OnceLock::new();
    TAB.get_or_init(|| KX_SRC.chars().zip(KX_DST.chars()).collect())
}

pub fn translate_kx_radicals(text: &str) -> String {
    let tab = kx_table();
    text.chars()
        .map(|ch| *tab.get(&ch).unwrap_or(&ch))
        .collect()
}

pub struct FontHashDao {
    pub char_map: HashMap<String, String>,
    pub hash_map: HashMap<String, String>,
}

impl FontHashDao {
    pub fn load_from_file(path: &Path) -> CxResult<Self> {
        let raw = fs::read_to_string(path).map_err(|e| {
            CxError::FontDecodeError(format!("加载字体映射表失败: {} - {e}", path.display()))
        })?;
        let char_map: HashMap<String, String> = serde_json::from_str(&raw).map_err(|e| {
            CxError::FontDecodeError(format!("解析字体映射表失败: {} - {e}", path.display()))
        })?;
        let hash_map: HashMap<String, String> = char_map
            .iter()
            .map(|(ch, h)| (h.clone(), ch.clone()))
            .collect();
        Ok(Self { char_map, hash_map })
    }

    pub fn find_char(&self, font_hash: &str) -> Option<&str> {
        self.hash_map.get(font_hash).map(String::as_str)
    }

    pub fn find_hash(&self, ch: &str) -> Option<&str> {
        self.char_map.get(ch).map(String::as_str)
    }
}

fn find_font_map_table_path() -> Option<PathBuf> {
    let mut candidates = Vec::new();
    if let Ok(exe) = std::env::current_exe() {
        for anc in exe.ancestors().take(5) {
            candidates.push(anc.join("resource").join("font_map_table.json"));
        }
    }
    if let Ok(cwd) = std::env::current_dir() {
        for anc in cwd.ancestors().take(4) {
            candidates.push(anc.join("resource").join("font_map_table.json"));
        }
    }
    candidates.into_iter().find(|p| p.is_file())
}

pub fn global_font_dao() -> &'static FontHashDao {
    static DAO: OnceLock<FontHashDao> = OnceLock::new();
    DAO.get_or_init(|| {
        if let Some(p) = find_font_map_table_path() {
            if let Ok(dao) = FontHashDao::load_from_file(&p) {
                return dao;
            }
        }
        if let Ok(char_map) = serde_json::from_str::<HashMap<String, String>>(include_str!(
            "../../resource/font_map_table.json"
        )) {
            let hash_map = char_map
                .iter()
                .map(|(ch, h)| (h.clone(), ch.clone()))
                .collect();
            return FontHashDao { char_map, hash_map };
        }
        FontHashDao {
            char_map: HashMap::new(),
            hash_map: HashMap::new(),
        }
    })
}

fn read_u16_be(data: &[u8], off: usize) -> Option<u16> {
    let bytes: [u8; 2] = data.get(off..off + 2)?.try_into().ok()?;
    Some(u16::from_be_bytes(bytes))
}

fn read_i16_be(data: &[u8], off: usize) -> Option<i16> {
    let bytes: [u8; 2] = data.get(off..off + 2)?.try_into().ok()?;
    Some(i16::from_be_bytes(bytes))
}

fn read_u32_be(data: &[u8], off: usize) -> Option<u32> {
    let bytes: [u8; 4] = data.get(off..off + 4)?.try_into().ok()?;
    Some(u32::from_be_bytes(bytes))
}

fn find_sfnt_tables(data: &[u8]) -> CxResult<HashMap<[u8; 4], (usize, usize)>> {
    if data.len() < 12 {
        return Err(CxError::FontDecodeError("TTF 数据过短".to_string()));
    }
    let num_tables = read_u16_be(data, 4).unwrap_or(0) as usize;
    let mut tables = HashMap::with_capacity(num_tables);
    for i in 0..num_tables {
        let rec = 12 + i * 16;
        if rec + 16 > data.len() {
            break;
        }
        let tag: [u8; 4] = data[rec..rec + 4].try_into().unwrap();
        let offset = read_u32_be(data, rec + 8).unwrap_or(0) as usize;
        let length = read_u32_be(data, rec + 12).unwrap_or(0) as usize;
        if offset <= data.len() && offset.saturating_add(length) <= data.len() {
            tables.insert(tag, (offset, length));
        }
    }
    Ok(tables)
}

fn parse_post_v2_names(post: &[u8], num_glyphs: usize) -> HashMap<usize, String> {
    let mut out = HashMap::new();
    if post.len() < 34 {
        return out;
    }
    let version = read_u32_be(post, 0).unwrap_or(0);
    if version != 0x0002_0000 {
        return out;
    }
    let post_num = read_u16_be(post, 32).unwrap_or(0) as usize;
    let count = post_num.min(num_glyphs);
    let idx_base = 34;
    let str_base = idx_base + post_num * 2;
    if str_base > post.len() {
        return out;
    }

    // Parse Pascal string table
    let mut extra_names: Vec<String> = Vec::new();
    let mut cursor = str_base;
    while cursor < post.len() {
        let slen = post[cursor] as usize;
        cursor += 1;
        if cursor + slen > post.len() {
            break;
        }
        extra_names.push(String::from_utf8_lossy(&post[cursor..cursor + slen]).into_owned());
        cursor += slen;
    }

    for gid in 0..count {
        let name_idx = read_u16_be(post, idx_base + gid * 2).unwrap_or(0) as usize;
        if name_idx >= 258 {
            if let Some(name) = extra_names.get(name_idx - 258) {
                out.insert(gid, name.clone());
            }
        }
    }
    out
}

fn parse_cmap_uni_names(cmap: &[u8]) -> HashMap<usize, String> {
    let mut out = HashMap::new();
    if cmap.len() < 4 {
        return out;
    }
    let num_sub = read_u16_be(cmap, 2).unwrap_or(0) as usize;
    for i in 0..num_sub {
        let rec = 4 + i * 8;
        if rec + 8 > cmap.len() {
            break;
        }
        let sub_off = read_u32_be(cmap, rec + 4).unwrap_or(0) as usize;
        if sub_off + 2 > cmap.len() {
            continue;
        }
        let fmt = read_u16_be(cmap, sub_off).unwrap_or(0);
        if fmt == 4 && sub_off + 14 <= cmap.len() {
            let seg_count = (read_u16_be(cmap, sub_off + 6).unwrap_or(0) / 2) as usize;
            let end_off = sub_off + 14;
            let start_off = end_off + seg_count * 2 + 2;
            let delta_off = start_off + seg_count * 2;
            let range_off = delta_off + seg_count * 2;
            if range_off + seg_count * 2 > cmap.len() {
                continue;
            }
            for s in 0..seg_count {
                let end_c = read_u16_be(cmap, end_off + s * 2).unwrap_or(0);
                let start_c = read_u16_be(cmap, start_off + s * 2).unwrap_or(0);
                if start_c == 0xFFFF && end_c == 0xFFFF {
                    break;
                }
                let delta = read_i16_be(cmap, delta_off + s * 2).unwrap_or(0) as i32;
                let ro_pos = range_off + s * 2;
                let ro = read_u16_be(cmap, ro_pos).unwrap_or(0) as usize;
                for cp in start_c..=end_c {
                    let gid = if ro == 0 {
                        ((cp as i32 + delta) & 0xFFFF) as usize
                    } else {
                        let ptr = ro_pos + ro + ((cp - start_c) as usize) * 2;
                        let g = read_u16_be(cmap, ptr).unwrap_or(0) as usize;
                        if g == 0 {
                            0
                        } else {
                            ((g as i32 + delta) & 0xFFFF) as usize
                        }
                    };
                    if gid > 0 {
                        out.entry(gid).or_insert_with(|| format!("uni{:04X}", cp));
                    }
                }
            }
        } else if fmt == 12 && sub_off + 16 <= cmap.len() {
            let num_groups = read_u32_be(cmap, sub_off + 12).unwrap_or(0) as usize;
            let groups_base = sub_off + 16;
            for g in 0..num_groups {
                let rec_off = groups_base + g * 12;
                if rec_off + 12 > cmap.len() {
                    break;
                }
                let start_c = read_u32_be(cmap, rec_off).unwrap_or(0);
                let end_c = read_u32_be(cmap, rec_off + 4).unwrap_or(0);
                let start_gid = read_u32_be(cmap, rec_off + 8).unwrap_or(0);
                if end_c < start_c || end_c - start_c > 65536 {
                    continue;
                }
                for cp in start_c..=end_c {
                    let gid = (start_gid + (cp - start_c)) as usize;
                    if gid > 0 {
                        out.entry(gid).or_insert_with(|| format!("uni{:X}", cp));
                    }
                }
            }
        }
    }
    out
}

/// Pure-Rust TrueType simple glyph MD5 hash matching `api/font_decoder.py::hash_glyph`.
fn hash_simple_glyph(glyph_bytes: &[u8]) -> Option<String> {
    if glyph_bytes.len() < 10 {
        return None;
    }
    let num_contours = read_i16_be(glyph_bytes, 0)?;
    if num_contours <= 0 {
        return None;
    }
    let nc = num_contours as usize;
    let mut cursor = 10usize;
    let mut end_pts = Vec::with_capacity(nc);
    for _ in 0..nc {
        end_pts.push(read_u16_be(glyph_bytes, cursor)? as usize);
        cursor += 2;
    }
    let num_pts = *end_pts.last()? + 1;
    if num_pts > 32_768 {
        return None;
    }
    let instr_len = read_u16_be(glyph_bytes, cursor)? as usize;
    cursor += 2 + instr_len;
    if cursor > glyph_bytes.len() {
        return None;
    }

    // Read flags with REPEAT_FLAG (0x08) expansion
    let mut flags = Vec::with_capacity(num_pts);
    while flags.len() < num_pts {
        let f = *glyph_bytes.get(cursor)?;
        cursor += 1;
        flags.push(f);
        if (f & 0x08) != 0 {
            let repeat = *glyph_bytes.get(cursor)? as usize;
            cursor += 1;
            for _ in 0..repeat {
                if flags.len() < num_pts {
                    flags.push(f);
                }
            }
        }
    }

    // Read delta-encoded X coordinates
    let mut xs = Vec::with_capacity(num_pts);
    let mut x: i32 = 0;
    for &f in &flags {
        let x_short = (f & 0x02) != 0;
        let x_same_or_pos = (f & 0x10) != 0;
        if x_short {
            let dx = *glyph_bytes.get(cursor)? as i32;
            cursor += 1;
            x += if x_same_or_pos { dx } else { -dx };
        } else if !x_same_or_pos {
            let dx = read_i16_be(glyph_bytes, cursor)? as i32;
            cursor += 2;
            x += dx;
        }
        xs.push(x);
    }

    // Read delta-encoded Y coordinates
    let mut ys = Vec::with_capacity(num_pts);
    let mut y: i32 = 0;
    for &f in &flags {
        let y_short = (f & 0x04) != 0;
        let y_same_or_pos = (f & 0x20) != 0;
        if y_short {
            let dy = *glyph_bytes.get(cursor)? as i32;
            cursor += 1;
            y += if y_same_or_pos { dy } else { -dy };
        } else if !y_same_or_pos {
            let dy = read_i16_be(glyph_bytes, cursor)? as i32;
            cursor += 2;
            y += dy;
        }
        ys.push(y);
    }

    let mut pos_data = String::with_capacity(num_pts * 8);
    let mut last_index = 0usize;
    for end_pt in end_pts {
        if end_pt >= num_pts || end_pt < last_index {
            return None;
        }
        for j in last_index..=end_pt {
            let on_curve = flags[j] & 0x01;
            use std::fmt::Write;
            let _ = write!(&mut pos_data, "{}{}{}", xs[j], ys[j], on_curve);
        }
        last_index = end_pt + 1;
    }

    let mut hasher = Md5::new();
    hasher.update(pos_data.as_bytes());
    Some(hex::encode(hasher.finalize()))
}

/// Parses raw TTF bytes and returns `{"uniXXXX": md5_hex}` identical to `api/font_decoder.py::font2map`.
pub fn parse_ttf_bytes_to_map(data: &[u8]) -> CxResult<HashMap<String, String>> {
    let tables = find_sfnt_tables(data)?;
    let (head_off, head_len) = *tables
        .get(b"head")
        .ok_or_else(|| CxError::FontDecodeError("TTF 缺少 head 表".to_string()))?;
    let (maxp_off, maxp_len) = *tables
        .get(b"maxp")
        .ok_or_else(|| CxError::FontDecodeError("TTF 缺少 maxp 表".to_string()))?;
    let (loca_off, loca_len) = *tables
        .get(b"loca")
        .ok_or_else(|| CxError::FontDecodeError("TTF 缺少 loca 表".to_string()))?;
    let (glyf_off, glyf_len) = *tables
        .get(b"glyf")
        .ok_or_else(|| CxError::FontDecodeError("TTF 缺少 glyf 表".to_string()))?;

    let head = &data[head_off..head_off + head_len];
    let maxp = &data[maxp_off..maxp_off + maxp_len];
    let loca = &data[loca_off..loca_off + loca_len];
    let glyf = &data[glyf_off..glyf_off + glyf_len];

    let index_to_loc_format = read_i16_be(head, 50)
        .ok_or_else(|| CxError::FontDecodeError("无效 head 表".to_string()))?;
    let num_glyphs = read_u16_be(maxp, 4)
        .ok_or_else(|| CxError::FontDecodeError("无效 maxp 表".to_string()))? as usize;

    let mut glyph_names = if let Some(&(post_off, post_len)) = tables.get(b"post") {
        parse_post_v2_names(&data[post_off..post_off + post_len], num_glyphs)
    } else {
        HashMap::new()
    };
    if glyph_names.is_empty() {
        if let Some(&(cmap_off, cmap_len)) = tables.get(b"cmap") {
            glyph_names = parse_cmap_uni_names(&data[cmap_off..cmap_off + cmap_len]);
        }
    }

    let get_loca = |gid: usize| -> Option<usize> {
        if index_to_loc_format == 0 {
            Some((read_u16_be(loca, gid * 2)? as usize) * 2)
        } else {
            Some(read_u32_be(loca, gid * 4)? as usize)
        }
    };

    let mut font_map = HashMap::new();
    for (gid, name) in glyph_names {
        if !name.starts_with("uni") || gid >= num_glyphs {
            continue;
        }
        let (Some(start), Some(end)) = (get_loca(gid), get_loca(gid + 1)) else {
            continue;
        };
        if end <= start || end > glyf.len() {
            continue;
        }
        if let Some(h) = hash_simple_glyph(&glyf[start..end]) {
            if !h.is_empty() {
                font_map.insert(name, h);
            }
        }
    }
    Ok(font_map)
}

pub const FONT_DATA_URL_PREFIX: &str = "data:application/font-ttf;charset=utf-8;base64,";

pub fn font2map_from_data_url(data_url_or_b64: &str) -> CxResult<HashMap<String, String>> {
    let b64 = data_url_or_b64
        .strip_prefix(FONT_DATA_URL_PREFIX)
        .unwrap_or(data_url_or_b64)
        .trim();
    let cleaned: String = b64.chars().filter(|c| !c.is_whitespace()).collect();
    let bytes = BASE64
        .decode(cleaned.as_bytes())
        .map_err(|e| CxError::FontDecodeError(format!("无法解码Base64字体数据: {e}")))?;
    parse_ttf_bytes_to_map(&bytes)
}

pub fn decrypt_with_dao(
    dst_fontmap: &HashMap<String, String>,
    encrypted_text: &str,
    dao: &FontHashDao,
) -> String {
    let mut out = String::with_capacity(encrypted_text.len());
    for ch in encrypted_text.chars() {
        let code_key = format!("uni{:X}", ch as u32);
        if let Some(h) = dst_fontmap.get(&code_key) {
            if let Some(orig_name) = dao.find_char(h) {
                if let Some(hex_part) = orig_name.strip_prefix("uni") {
                    if let Ok(cp) = u32::from_str_radix(hex_part, 16) {
                        if let Some(decoded_ch) = char::from_u32(cp) {
                            out.push(decoded_ch);
                            continue;
                        }
                    }
                }
            }
        }
        out.push(ch);
    }
    translate_kx_radicals(&out)
}

pub fn decrypt(dst_fontmap: &HashMap<String, String>, encrypted_text: &str) -> String {
    decrypt_with_dao(dst_fontmap, encrypted_text, global_font_dao())
}

pub struct FontDecoder {
    font_map: Option<HashMap<String, String>>,
}

impl FontDecoder {
    pub fn from_html(html_content: &str) -> Self {
        let mut dec = Self { font_map: None };
        dec.init_font_map(html_content);
        dec
    }

    fn init_font_map(&mut self, html_content: &str) {
        let doc = Html::parse_document(html_content);
        let sel = Selector::parse("style#cxSecretStyle").expect("valid selector");
        let Some(style_el) = doc.select(&sel).next() else {
            self.font_map = None;
            return;
        };
        let style_text: String = style_el.text().collect();
        let re = Regex::new(r"base64,([\s\S]+?)'").expect("valid regex");
        if let Some(caps) = re.captures(&style_text) {
            let b64 = &caps[1];
            if let Ok(map) = font2map_from_data_url(b64) {
                if !map.is_empty() {
                    self.font_map = Some(map);
                    return;
                }
            }
        }
        self.font_map = None;
    }

    pub fn is_ready(&self) -> bool {
        self.font_map.as_ref().map(|m| !m.is_empty()).unwrap_or(false)
    }

    pub fn decode(&self, target_str: &str) -> CxResult<String> {
        let Some(ref fm) = self.font_map else {
            return Err(CxError::FontDecodeError("字体映射未初始化，无法解码".to_string()));
        };
        Ok(decrypt(fm, target_str))
    }
}
