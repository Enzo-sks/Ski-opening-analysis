import requests

geoip_key = '5293cc9d437cf786fcb6f4afe501bc1a'
url = 'https://api.ipstack.com/check?access_key=' + geoip_key
#print(url)

"""{"ip": "137.194.255.149", "type": "ipv4", "continent_code": "EU", "continent_name": "Europe", "country_code": "FR", "country_name": "France", "region_code": "FR-91", "region_name": "Essonne", "city": "Orsay", "zip": "91400", "latitude": 48.697200775146484, "longitude": 2.1895999908447266, "msa": null, "dma": null, "radius": "0", "ip_routing_type": "fixed", "connection_type": "tx", "location": {"geoname_id": 6454880, "capital": "Paris", "languages": [{"code": "fr", "name": "French", "native": "Fran\u00e7ais"}], "country_flag": "https://assets.ipstack.com/flags/fr.svg", "country_flag_emoji": "\ud83c\uddeb\ud83c\uddf7", "country_flag_emoji_unicode": "U+1F1EB U+1F1F7", "calling_code": "33", "is_eu": true}}"""

resp = requests.get(url)
resp

data = resp.json()

#print("Longitude:", data['longitude'], "Latitude:", data['latitude'])

openweathermap_url = 'https://api.openweathermap.org/data/2.5'

params = {
    'lat': data['latitude'],
    'lon': data['longitude'],
    'appid': 'ffb7B9808e07c9135bdcc7d1e867253d'
}
get_weather_url = openweathermap_url + '/weather'
resp = requests.get(get_weather_url, params=params)
data = resp.json()
#print(get_weather_url)
print("Weather in", data['name'], ":", data['weather'][0]['description'], "Temperature:", ( data['main']['temp'] - 273.15 ), "°C") # temp in Kelvin, convert to Celsius





