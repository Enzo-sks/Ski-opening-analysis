from bs4 import BeautifulSoup as bs
import requests
import pandas as pd


r=requests.get('https://www.skiinfo.fr/alpes-du-nord/dates-ouverture-stations')
print(r.status_code)
html=r.text
with open("qlq_stations_date-d'ouverture.html", "w", encoding="utf-8") as f:
    f.write(html)

soup=bs(html, 'html.parser')


stations = soup.find_all('div', class_='border-b border-border px-4 py-4 last:border-b-0')

for station in stations:
    nom = station.find('a').get_text(strip=True)
    date = station.find('dd').get_text(strip=True)

    print(nom, ":", date)