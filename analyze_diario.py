import re

with open('out.html', 'r', encoding='utf-16le', errors='ignore') as f:
    text = f.read()

urls = re.findall(r'(https://[^\"]+)', text)
for u in urls:
    if 'g1.globo' in u:
        print('Found:', u)
