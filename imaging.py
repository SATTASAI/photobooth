from PIL import Image, ImageDraw, ImageEnhance, ImageFont, ImageOps

FRAMES = {
    'Classic': ('#fbf7ee', '#302723', 0),
    'Lavender': ('#e5ddff', '#684b9a', 1),
    'Film Noir': ('#22232a', '#ffffff', 2),
    'Rose Gold': ('#fae2df', '#875251', 3),
    'Forest': ('#dee9dd', '#385e4c', 4),
    'Midnight': ('#182f4b', '#dfb56b', 5),
    'Ocean': ('#dff5ff', '#216e88', 6),
    'Confetti': ('#fff1d9', '#b85067', 7),
}
FILTERS = ('Original', 'Warm', 'Cool', 'Black & White', 'Vintage', 'Vivid')
POSES = {
    'คนเดี่ยว': ('เอียงไหล่เล็กน้อย มองกล้อง', 'ชูสองนิ้วข้างแก้ม', 'หันข้างแล้วหันหน้ากลับมามองกล้อง'),
    'คู่': ('ยืนชิดกัน หันไหล่เข้าหากัน', 'ทำมือรูปหัวใจเข้าหากัน', 'เอนศีรษะเข้าหากันแล้วมองกล้อง'),
    'กลุ่ม': ('ยืนสลับแถวให้เห็นหน้าครบ', 'คนหน้าและคนหลังชูมือคนละระดับ', 'ทุกคนขยับเข้าหากลางภาพ'),
}


def filtered(image, preset):
    if preset == 'Black & White':
        return ImageOps.grayscale(image).convert('RGB')
    if preset == 'Vivid':
        return ImageEnhance.Contrast(ImageEnhance.Color(image).enhance(1.27)).enhance(1.09)
    if preset == 'Vintage':
        tint = ImageOps.colorize(ImageOps.grayscale(image), '#38241d', '#ffe7bc')
        return Image.blend(image, tint, .52)
    if preset in ('Warm', 'Cool'):
        color = '#ffad79' if preset == 'Warm' else '#91b9f9'
        return Image.blend(image, Image.new('RGB', image.size, color), .12)
    return image


def compose(images, paper, frame, preset):
    width = 600 if paper == '2 × 6' else 1200
    background, accent, style = FRAMES[frame]
    result = Image.new('RGB', (width, 1800), background)
    draw = ImageDraw.Draw(result)
    draw.rounded_rectangle((18, 18, width - 19, 1781), radius=34, outline=accent, width=3)
    draw.line((58, 140, width - 58, 140), fill=accent, width=3)
    font = ImageFont.load_default(size=48 if width == 1200 else 34)
    draw.text((width // 2, 88), 'PHOTO BOOTH', fill=accent, font=font, anchor='mm')
    if width == 600:
        sizes = [(48, 175 + index * 506, 504, 475) for index in range(3)]
    else:
        sizes = [(64, 184, 1072, 1455)]
    for image, (x, y, w, h) in zip(images, sizes, strict=True):
        fitted = ImageOps.fit(filtered(image, preset), (w, h), method=Image.Resampling.LANCZOS)
        mask = Image.new('L', (w, h))
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), radius=18 + style * 4, fill=255)
        result.paste(fitted, (x, y), mask)
    for index in range(5 + style):
        x = width // 2 + int((index - (4 + style) / 2) * 21)
        y = 1724 + (style % 3) * (index % 2) * 6
        draw.polygon([(x, y - 6), (x + 6, y), (x, y + 6), (x - 6, y)], fill=accent)
    return result


def print_layout(photo):
    if photo.size == (1200, 1800):
        return photo
    if photo.size != (600, 1800):
        raise ValueError('Invalid print layout')
    sheet = Image.new('RGB', (1200, 1800), 'white')
    sheet.paste(photo, (0, 0))
    sheet.paste(photo, (600, 0))
    draw = ImageDraw.Draw(sheet)
    for y in range(0, 1800, 24):
        draw.line((600, y, 600, y + 9), fill='#716c71', width=1)
    return sheet


def pose_card(group, index):
    result = Image.new('RGB', (480, 260), '#242036')
    draw = ImageDraw.Draw(result)
    positions = {'คนเดี่ยว': [240], 'คู่': [174, 306], 'กลุ่ม': [120, 200, 280, 360]}[group]
    for offset, x in enumerate(positions):
        y = 89 - (16 if group == 'กลุ่ม' and offset % 2 else 0)
        draw.ellipse((x - 22, y - 34, x + 22, y + 10), outline='#eadfff', width=5)
        draw.line([(x, y + 20), (x, y + 90)], fill='#c8abff', width=8)
        hands = [
            [(x - 50, y + 61), (x + 48, y + 62)],
            [(x - 48, y + 56), (x + 36, y - 12)],
            [(x - 47, y + 18), (x + 49, y + 27)],
        ][index % 3]
        if offset % 2:
            hands.reverse()
        for hand in hands:
            draw.line([(x, y + 30), hand], fill='#c8abff', width=7)
        draw.line([(x - 24, y + 130), (x, y + 88), (x + 24, y + 130)], fill='#c8abff', width=7)
    return result
