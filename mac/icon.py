"""The app icon: a sheet of paper with a checked line. Usage: icon.py OUT.icns"""
import sys

from PIL import Image, ImageDraw

img = Image.new("RGBA", (1024, 1024), (0, 0, 0, 0))
d = ImageDraw.Draw(img)
d.rounded_rectangle((90, 90, 934, 934), 190, fill="#1f6feb")
d.rounded_rectangle((290, 210, 734, 814), 36, fill="white")
for y in (320, 410, 500):
    d.rounded_rectangle((360, y, 664, y + 34), 17, fill="#c3d3ea")
d.rounded_rectangle((350, 590, 674, 720), 20, fill="#ffd978")
d.line([(440, 655), (495, 700), (590, 612)], fill="#1a7f4b", width=34, joint="curve")
img.save(sys.argv[1], format="ICNS")
