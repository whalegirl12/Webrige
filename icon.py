from PIL import Image, ImageDraw

canvas = Image.new('RGBA', (256, 256), (0, 0, 0, 0))
pen = ImageDraw.Draw(canvas)
pen.rounded_rectangle((12, 12, 244, 244), radius=58, fill='#075954')
pen.line([(51, 91), (84, 165), (128, 106), (172, 165), (205, 91)], fill='#E4FBF6', width=23, joint='curve')
for point in [(51, 91), (205, 91)]:
    x, y = point
    pen.ellipse((x - 11, y - 11, x + 11, y + 11), fill='#E4FBF6')
canvas.save('Webrige.ico', sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
