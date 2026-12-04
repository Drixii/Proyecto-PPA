"""Imagen con las tasas de un pais de origen hacia todos sus destinos.

Se dibuja aqui con los datos reales. Hubo una version que le pedia la imagen
entera a un generador y no sirvio: esos modelos no escriben digitos de forma
fiable —cambiaban un 3 por un 8, se saltaban una coma, y una vez pusieron
Canada diez veces mas alto— y esto es una tabla de cambio que se le manda a un
cliente. Dibujada, sale identica cada vez, en menos de un segundo y gratis.

Hay dos formas de fondo:

- Subida. Se sube por pais una imagen ya terminada, con su fondo y todas sus
  letras, y aqui solo se dibuja encima la tabla, en el sitio que se haya
  colocado con el editor. Ver `guardar_fondo` y `POSICION_POR_DEFECTO`.
- Automatica, si no hay ninguna subida: foto del pais, velo azul y la cabecera
  y el pie dibujados tambien aqui.

Si el fondo subido es un GIF animado, el mismo cartel se puede bajar en video:
la tabla se dibuja una vez y se pega sobre cada fotograma. Ver `generar_video`.
"""
import io
import json
import logging
import os
import uuid
from datetime import datetime

import httpx
from PIL import Image, ImageDraw, ImageEnhance, ImageFont, ImageOps

log = logging.getLogger("ppa")

ASSETS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets")
FUENTES = os.path.join(ASSETS, "fonts")
LOGO = os.path.join(ASSETS, "logo.png")
CACHE_FONDOS = os.path.join(ASSETS, "fondos_cache")

# Los fondos que sube el super admin. Van en uploads/, junto a los comprobantes
# y los avatares: es el directorio que no esta en git, asi que un deploy no se
# los lleva por delante.
FONDOS_SUBIDOS = os.path.join("uploads", "fondos")

# Montserrat va con el logo. Si faltara el fichero se cae a DejaVu, que es lo
# unico que trae el sistema: fea pero legible, mejor que no generar la imagen.
DEJAVU = "/usr/share/fonts/truetype/dejavu"
PESOS = {
    "medium": (os.path.join(FUENTES, "Montserrat-Medium.ttf"), os.path.join(DEJAVU, "DejaVuSans.ttf")),
    "semi": (os.path.join(FUENTES, "Montserrat-SemiBold.ttf"), os.path.join(DEJAVU, "DejaVuSans-Bold.ttf")),
    "bold": (os.path.join(FUENTES, "Montserrat-Bold.ttf"), os.path.join(DEJAVU, "DejaVuSans-Bold.ttf")),
    "extra": (os.path.join(FUENTES, "Montserrat-ExtraBold.ttf"), os.path.join(DEJAVU, "DejaVuSans-Bold.ttf")),
    "black": (os.path.join(FUENTES, "Montserrat-Black.ttf"), os.path.join(DEJAVU, "DejaVuSans-Bold.ttf")),
}

AZUL = (10, 30, 88)            # azul de la marca, el de las pastillas oscuras
AZUL_HONDO = (5, 16, 52)
PILDORA = (255, 255, 255)
TEXTO_PAIS = (10, 30, 88)
TEXTO_TITULO = (255, 255, 255)
TEXTO_SUAVE = (186, 209, 245)

# Tamano final, siempre el mismo: las dos vias —dibujada y por IA— terminan
# aqui, asi que las imagenes son intercambiables y encajan donde se publiquen.
ANCHO_FINAL, ALTO_FINAL = 560, 827

# Se dibuja al doble y se reduce al final: a 560 px de ancho el texto directo
# sale con los bordes sucios, y reducir desde el doble lo deja limpio.
ESCALA = 2
ANCHO = ANCHO_FINAL * ESCALA
ALTO = ALTO_FINAL * ESCALA
MARGEN = 24 * ESCALA
ESPACIO = 5 * ESCALA

_banderas: dict[str, Image.Image] = {}
_fondos: dict[str, Image.Image] = {}


def _fuente(peso: str, tam: int) -> ImageFont.FreeTypeFont:
    """Montserrat del peso pedido; DejaVu si no esta; la de Pillow si tampoco."""
    for ruta in PESOS.get(peso, PESOS["bold"]):
        try:
            return ImageFont.truetype(ruta, tam)
        except OSError:
            continue
    return ImageFont.load_default()


def _ancho(texto: str, fuente: ImageFont.FreeTypeFont, espaciado: int = 0) -> int:
    base = fuente.getlength(texto)
    return int(base + espaciado * max(len(texto) - 1, 0))


def _encaja(peso: str, texto: str, tam: int, maximo: int, espaciado: int = 0):
    """Baja el cuerpo hasta que el texto quepa. 'REPÚBLICA DOMINICANA' es largo."""
    while tam > 8:
        f = _fuente(peso, tam)
        if _ancho(texto, f, espaciado) <= maximo:
            return f
        tam -= 1
    return _fuente(peso, 8)


def reparte_filas(cuantas: int, arriba: int, abajo: int):
    """Alto de cada pastilla y la `y` de la primera.

    Solo depende del rectangulo del editor: el tamano de letra NO entra aqui a
    proposito. La pastilla es la que es y la letra crece dentro de ella; hubo
    una version en que la letra engordaba tambien la pastilla y no era lo que
    se queria.

    Lo replica el editor en pantalla; si cambia aqui, cambia alli.
    """
    n = max(cuantas, 1)
    alto_fila = max(int((abajo - arriba) / n) - ESPACIO, 16 * ESCALA)
    # Con pocos destinos no tiene sentido estirarlas hasta parecer botones;
    # entonces sobra sitio y la lista se centra, que si no queda coja.
    alto_fila = min(alto_fila, int(42 * ESCALA))
    sobra = (abajo - arriba) - (alto_fila + ESPACIO) * n + ESPACIO
    return alto_fila, arriba + max(sobra, 0) // 2


# Como se abrevian los nombres que no caben. Solo los largos: 'Chile' o 'Perú'
# se quedan como estan, que ya son cortos.
ABREVIATURAS = {
    "Estados Unidos": "EEUU",
    "Venezuela": "VNZLA",
    "República Dominicana": "R. DOM.",
    "Costa Rica": "C. RICA",
    "Reino Unido": "R. UNIDO",
    "Guatemala": "GUATE",
    "Argentina": "ARG",
    "Colombia": "COL",
    "Paraguay": "PARAG.",
    "Uruguay": "URUG.",
}

# Que se escribe en cada fila. Lo elige el editor.
ETIQUETAS = ("pais", "abrev", "divisa")


def abrevia(nombre: str) -> str:
    return ABREVIATURAS.get(nombre, nombre)


SOMBRA = (6, 16, 46)
TEXTO_DIVISA = (59, 130, 246)   # el azul claro del pais pequeno bajo la divisa


def _escribe(d: ImageDraw.ImageDraw, xy, texto, fuente, fill, espaciado=0,
             anchor="lm", sombra=False):
    """Como draw.text, pero con espaciado entre letras (el 'D E S D E').

    `sombra` dibuja una copia oscura desplazada: el texto de la cabecera va en
    blanco encima de una foto, y sobre un cielo claro se perderia.
    """
    if sombra:
        salto = max(int(fuente.size * 0.05), ESCALA)
        _escribe(d, (xy[0] + salto, xy[1] + salto), texto, fuente, SOMBRA, espaciado, anchor)

    if not espaciado:
        d.text(xy, texto, font=fuente, fill=fill, anchor=anchor)
        return
    x, y = xy
    total = _ancho(texto, fuente, espaciado)
    if anchor[0] == "m":
        x -= total // 2
    elif anchor[0] == "r":
        x -= total
    for letra in texto:
        d.text((x, y), letra, font=fuente, fill=fill, anchor="l" + anchor[1])
        x += fuente.getlength(letra) + espaciado


def _bandera(iso2: str, alto: int) -> Image.Image | None:
    """Bandera redondeada, descargada una vez y guardada en memoria."""
    if not iso2:
        return None
    clave = f"{iso2}:{alto}"
    if clave in _banderas:
        return _banderas[clave]
    try:
        r = httpx.get(f"https://flagcdn.com/w320/{iso2.lower()}.png", timeout=10)
        if r.status_code != 200:
            return None
        img = Image.open(io.BytesIO(r.content)).convert("RGBA")
    except Exception:
        return None

    # Cuadrada y recortada en circulo, como en la referencia.
    lado = min(img.size)
    izq = (img.width - lado) // 2
    arr = (img.height - lado) // 2
    img = img.crop((izq, arr, izq + lado, arr + lado)).resize((alto, alto), Image.LANCZOS)

    # El circulo se dibuja a 4x y se reduce: si no, el borde sale escalonado.
    mascara = Image.new("L", (alto * 4, alto * 4), 0)
    ImageDraw.Draw(mascara).ellipse((0, 0, alto * 4 - 1, alto * 4 - 1), fill=255)
    img.putalpha(mascara.resize((alto, alto), Image.LANCZOS))

    _banderas[clave] = img
    return img


# Que foto lleva de fondo cada pais. Van articulos de un monumento o un barrio
# concreto, no del pais ni de la capital: esos suelen llevar de portada un mapa,
# la bandera o un collage de seis fotos, y de fondo eso queda fatal.
FOTOS = {
    "CL": "Costanera Center", "CO": "Cartagena de Indias",
    "AR": "Obelisco de Buenos Aires", "VE": "Salto Ángel",
    "PE": "Machu Picchu", "MX": "Paseo de la Reforma",
    "BR": "Cristo Redentor", "EC": "Quito", "PA": "Ciudad de Panamá",
    "US": "Puente de Brooklyn", "CA": "Torre CN",
    "UY": "Rambla de Montevideo", "PY": "Asunción", "BO": "La Paz",
    "CR": "Volcán Arenal", "DO": "Santo Domingo",
    "EU": "Grand Place", "ES": "Gran Vía (Madrid)", "IT": "Coliseo",
    "PT": "Torre de Belém", "FR": "Torre Eiffel", "DE": "Puerta de Brandeburgo",
    "GB": "Tower Bridge",
}

# Wikipedia devuelve 403 a los agentes anonimos; su politica pide identificarse
# con algo por donde contactar. Va el dominio, no un correo de nadie.
AGENTE = {"User-Agent": "KSAGlobalEvolution/1.0 (https://ksaglobal-evolution.com)"}


def _cubre(img: Image.Image, ancho: int, alto: int) -> Image.Image:
    """Recorta y escala la foto para llenar el lienzo sin deformarla."""
    escala = max(ancho / img.width, alto / img.height)
    nueva = img.resize(
        (max(round(img.width * escala), ancho), max(round(img.height * escala), alto)),
        Image.LANCZOS,
    )
    izq = (nueva.width - ancho) // 2
    arr = (nueva.height - alto) // 3      # un poco por encima del centro: el cielo manda
    return nueva.crop((izq, arr, izq + ancho, arr + alto))


def _fondo_pais(iso2: str, nombre: str) -> Image.Image | None:
    """Foto de fondo del pais, ya recortada al tamano del lienzo.

    Primero un fichero propio en assets/fondos/<iso2>.jpg —asi se puede poner
    la que uno quiera—; si no lo hay, la foto de portada que Wikipedia tiene
    para el monumento de FOTOS.

    Se guarda recortada, no original: las de Wikipedia llegan a 8000x6000 y
    tener varias enteras en memoria son cientos de megas para nada.
    """
    if not iso2:
        return None
    if iso2 in _fondos:
        return _fondos[iso2]

    propia = os.path.join(ASSETS, "fondos", f"{iso2.lower()}.jpg")
    cacheada = os.path.join(CACHE_FONDOS, f"{iso2.lower()}.jpg")
    if os.path.exists(cacheada):
        try:
            img = Image.open(cacheada).convert("RGB")
            _fondos[iso2] = img
            return img
        except Exception:
            pass

    try:
        if os.path.exists(propia):
            img = Image.open(propia).convert("RGB")
        else:
            articulo = FOTOS.get(iso2.upper(), nombre)
            url = "https://es.wikipedia.org/api/rest_v1/page/summary/" + articulo.replace(" ", "_")
            datos = httpx.get(url, timeout=15, headers=AGENTE, follow_redirects=True).json()
            fuente = (datos.get("originalimage") or datos.get("thumbnail") or {}).get("source")
            if not fuente:
                return None
            crudo = httpx.get(fuente, timeout=30, headers=AGENTE, follow_redirects=True).content
            img = Image.open(io.BytesIO(crudo)).convert("RGB")
        img = _cubre(img, ANCHO, ALTO)
        # Muchas fotos de Wikipedia son de atardecer o van subexpuestas, y bajo
        # el velo azul quedan en un gris sucio. Se suben un punto para que se
        # note que hay una ciudad detras.
        img = ImageEnhance.Brightness(img).enhance(1.18)
        img = ImageEnhance.Color(img).enhance(1.15)
        img = ImageEnhance.Contrast(img).enhance(1.06)
    except Exception:
        return None

    try:
        os.makedirs(CACHE_FONDOS, exist_ok=True)
        img.save(cacheada, "JPEG", quality=88)
    except Exception:
        pass  # sin cache se vuelve a pedir, no es grave
    _fondos[iso2] = img
    return img


def formatea_tasa(valor: float) -> str:
    """Numero legible sin perder precision en monedas muy pequenas.

    Un peso chileno vale 0,00483 reales: con dos decimales saldria 0,00 y la
    imagen no diria nada. Se conservan TRES cifras significativas —0,0123 /
    0,00123 / 0,000123— y se usa coma decimal, que es como se lee en la region.
    Con cuatro, los numeros largos empujaban al nombre del pais y lo encogian.

    De 1 a 99,99 van siempre DOS decimales, aunque sean ceros: 1,00 y 5,50, no
    1 y 5,5. Un numero pelado en un cartel de tasas se lee como si faltara
    algo, y la columna queda despareja cuando unos traen coma y otros no.

    De 100 para arriba se redondea a entero: 872,98 se lee 873. Los decimales
    ahi no dicen nada —nadie decide un envio por 98 centesimos de bolivar— y
    solo alargan el numero en un cartel que se mira de lejos.
    """
    if valor is None:
        return "—"
    # Se mira el valor YA redondeado a dos decimales: 99,999 con el crudo
    # caia en la rama de los decimales y salia "100,00", un numero de tres
    # cifras con coma en una columna donde el resto va entero.
    if round(valor, 2) >= 100:
        texto = f"{valor:,.0f}".replace(",", ".")
    elif valor >= 1:
        # Sin quitar los ceros de la derecha: eso es lo que dejaba 1 y 5,5.
        texto = f"{valor:.2f}".replace(".", ",")
    else:
        # Tres cifras significativas: 0,00483 en vez de 0,00.
        #
        # El bucle cuenta cuantos ceros hay detras de la coma antes del primer
        # digito, y se piden esos mas tres. Empezaba en 3 y salia uno de mas:
        # 0,0009594 en vez de 0,000959.
        decimales = 2
        v = valor
        while v < 1 and decimales < 9:
            v *= 10
            decimales += 1
        texto = f"{valor:.{decimales}f}".rstrip("0").rstrip(".").replace(".", ",")
    return texto




def _a_tamano_final(img: Image.Image) -> bytes:
    """Deja la imagen exactamente en 560x827 y la devuelve como PNG."""
    if img.size != (ANCHO_FINAL, ALTO_FINAL):
        img = img.convert("RGB").resize((ANCHO_FINAL, ALTO_FINAL), Image.LANCZOS)
    salida = io.BytesIO()
    img.save(salida, "PNG", optimize=True)
    return salida.getvalue()


def _lienzo_de_fondo(origen: dict) -> Image.Image:
    """Foto del pais a toda pagina, con el velo azul que deja leer encima.

    El velo es casi transparente arriba —ahi se ve la ciudad— y se cierra
    hacia abajo, que es donde van las pastillas: sin eso, una foto clara deja
    el texto blanco del titulo ilegible y una oscura apaga las banderas.
    """
    fondo = _fondo_pais(origen.get("iso2", ""), origen.get("name", ""))
    if fondo is None:
        # Sin foto, degradado liso: la imagen sale igual, solo mas sobria.
        fondo = Image.new("RGB", (ANCHO, ALTO))
        dd = ImageDraw.Draw(fondo)
        for y in range(ALTO):
            p = y / max(ALTO - 1, 1)
            dd.line([(0, y), (ANCHO, y)],
                    fill=tuple(int(a + (b - a) * p) for a, b in zip(AZUL, AZUL_HONDO)))
        return fondo
    return _velo(fondo)


def _velo(fondo: Image.Image) -> Image.Image:
    """El azul de la marca por encima de la foto, para que se lea lo de arriba."""
    velo = Image.new("RGBA", (ANCHO, ALTO))
    dv = ImageDraw.Draw(velo)
    for y in range(ALTO):
        p = y / max(ALTO - 1, 1)
        # Arriba casi no tapa —ahi se ve la ciudad— y abajo cierra del todo,
        # que es donde van las pastillas y no puede competir nada con ellas.
        alfa = int(255 * (0.14 + 0.72 * (p ** 1.7)))
        color = tuple(int(a + (b - a) * p) for a, b in zip(AZUL, AZUL_HONDO))
        dv.line([(0, y), (ANCHO, y)], fill=color + (alfa,))

    # Sombra suave en la franja de arriba: el titulo va en blanco y ahi la foto
    # suele ser cielo claro, donde el blanco sobre blanco no se lee. Va en su
    # propia capa porque draw.line pisa el alfa en vez de sumarlo.
    sombra = Image.new("RGBA", (ANCHO, ALTO))
    ds = ImageDraw.Draw(sombra)
    banda = int(ALTO * 0.46)
    for y in range(banda):
        alfa = int(255 * 0.34 * (1 - y / banda) ** 1.4)
        ds.line([(0, y), (ANCHO, y)], fill=AZUL_HONDO + (alfa,))

    fondo = Image.alpha_composite(fondo.convert("RGBA"), velo)
    return Image.alpha_composite(fondo, sombra).convert("RGB")


def _cabecera(img: Image.Image, d: ImageDraw.ImageDraw, origen: dict) -> int:
    """Logo, DESDE <PAIS>, la pastilla de 'TASAS DE CAMBIO' y la fecha.

    Devuelve la y donde puede empezar la lista.
    """
    centro = ANCHO // 2
    y = MARGEN

    # Logo: el globo a la izquierda y la marca a su derecha, todo centrado.
    marca = _fuente("extra", int(26 * ESCALA))
    bajo_marca = _fuente("semi", int(7 * ESCALA))
    esp_bajo = int(2.6 * ESCALA)
    try:
        globo = Image.open(LOGO).convert("RGBA")
        lado = int(34 * ESCALA)
        globo = globo.resize((lado, int(globo.height * lado / globo.width)), Image.LANCZOS)
    except Exception:
        globo, lado = None, 0

    ancho_texto = max(marca.getlength("KSA"), _ancho("GLOBAL EVOLUTION", bajo_marca, esp_bajo))
    hueco = int(8 * ESCALA) if globo else 0
    total = lado + hueco + ancho_texto
    x = centro - total / 2
    if globo:
        img.paste(globo, (int(x), y), globo)
        x += lado + hueco
    _escribe(d, (x, y + int(4 * ESCALA)), "KSA", marca, TEXTO_TITULO, anchor="la", sombra=True)
    _escribe(d, (x + int(1 * ESCALA), y + int(32 * ESCALA)), "GLOBAL EVOLUTION",
             bajo_marca, TEXTO_SUAVE, esp_bajo, anchor="la", sombra=True)
    y += int(52 * ESCALA)

    # DESDE / PAIS
    f_desde = _fuente("semi", int(20 * ESCALA))
    _escribe(d, (centro, y), "DESDE", f_desde, TEXTO_TITULO, int(9 * ESCALA), anchor="ma", sombra=True)
    y += int(28 * ESCALA)

    nombre = origen["name"].upper()
    f_pais = _encaja("black", nombre, int(54 * ESCALA), ANCHO - MARGEN * 2)
    _escribe(d, (centro, y), nombre, f_pais, TEXTO_TITULO, anchor="ma", sombra=True)
    y += int(f_pais.size * 1.02)

    # Pastilla azul con la bandera del origen y 'TASAS DE CAMBIO'.
    alto_p = int(30 * ESCALA)
    f_tc = _fuente("bold", int(13 * ESCALA))
    esp_tc = int(2 * ESCALA)
    lado_b = int(alto_p * 0.86)
    ancho_p = int(lado_b + 10 * ESCALA + _ancho("TASAS DE CAMBIO", f_tc, esp_tc) + 22 * ESCALA)
    x0 = centro - ancho_p // 2
    d.rounded_rectangle([(x0, y), (x0 + ancho_p, y + alto_p)], radius=alto_p // 2, fill=AZUL)
    bandera = _bandera(origen.get("iso2", ""), lado_b)
    if bandera:
        img.paste(bandera, (x0 + (alto_p - lado_b) // 2, y + (alto_p - lado_b) // 2), bandera)
    _escribe(d, (x0 + lado_b + int(12 * ESCALA), y + alto_p // 2), "TASAS DE CAMBIO",
             f_tc, TEXTO_TITULO, esp_tc, anchor="lm")
    y += alto_p + int(10 * ESCALA)

    _escribe(d, (centro, y), "ACTUALIZADAS HOY", _fuente("semi", int(9 * ESCALA)),
             TEXTO_SUAVE, int(3 * ESCALA), anchor="ma", sombra=True)
    return y + int(19 * ESCALA)


def _pie(d: ImageDraw.ImageDraw) -> int:
    """Barra de abajo. Devuelve la y en la que empieza, para no pisarla."""
    alto_b = int(26 * ESCALA)
    y = ALTO - MARGEN - alto_b
    d.rounded_rectangle([(MARGEN, y), (ANCHO - MARGEN, y + alto_b)],
                        radius=alto_b // 2, fill=AZUL)
    _escribe(d, (ANCHO // 2, y + alto_b // 2), "SEGURIDAD  •  CONFIANZA  •  MEJORES TASAS",
             _fuente("semi", int(9 * ESCALA)), TEXTO_SUAVE, int(2 * ESCALA), anchor="mm")
    return y


def _dibuja_filas(img: Image.Image, d: ImageDraw.ImageDraw, filas: list[dict],
                  izq: int, arriba: int, der: int, abajo: int,
                  letra: float = 1.0, negrita: bool = True,
                  etiqueta: str = "pais") -> None:
    """Pinta la tabla dentro del rectangulo dado.

    Va aparte porque las filas son lo unico que no cambia: se dibujan igual en
    el hueco entre la cabecera y el pie de la version automatica y en el sitio
    donde se haya colocado el bloque sobre una imagen subida.

    `letra` agranda o encoge el texto SIN tocar la pastilla: el alto de la fila
    y el hueco alrededor siguen igual, solo cambia el cuerpo de la fuente.

    `negrita` elige el grosor. Sin ella no se pasa a fina del todo: se baja un
    par de pesos, que es lo que se lee bien a este tamano.
    """
    peso_pais, peso_tasa = ("bold", "extra") if negrita else ("medium", "semi")
    alto_fila, y = reparte_filas(len(filas), arriba, abajo)

    # Los huecos de dentro de la pastilla no crecen con la letra, la dividen:
    # asi el texto se lleva el sitio que antes era aire y puede acercarse al
    # borde. La pastilla no se mueve.
    holgura = max(letra, 1.0)
    # Tope para que el texto no se salga por arriba y por abajo de la pastilla.
    tope = int(alto_fila * 0.62)
    for fila in filas:
        d.rounded_rectangle([(izq, y), (der, y + alto_fila)],
                            radius=alto_fila // 2, fill=PILDORA)

        lado = int(alto_fila * 0.80)
        bandera = _bandera(fila.get("iso2", ""), lado)
        if bandera:
            img.paste(bandera, (izq + (alto_fila - lado) // 2, y + (alto_fila - lado) // 2), bandera)

        # La tasa manda: se dibuja primero y el nombre usa lo que sobre. Las
        # dos pasan por _encaja, asi que subir la letra nunca desborda la
        # pastilla: cuando ya no cabe, deja de crecer.
        x_nombre = izq + lado + int(alto_fila * 0.34 / holgura)
        borde_tasa = der - int(alto_fila * 0.34 / holgura)

        # Algunas filas traen el texto ya hecho (un porcentaje, por ejemplo).
        texto_tasa = fila.get("texto") or formatea_tasa(fila.get("tasa"))
        f_tasa = _encaja(peso_tasa, texto_tasa,
                         min(max(int(alto_fila * 0.42 * letra), 10 * ESCALA), tope),
                         borde_tasa - x_nombre)
        d.text((borde_tasa, y + alto_fila // 2), texto_tasa,
               font=f_tasa, fill=TEXTO_PAIS, anchor="rm")

        hueco = borde_tasa - _ancho(texto_tasa, f_tasa) - int(8 * ESCALA) - x_nombre
        cuerpo = min(max(int(alto_fila * 0.34 * letra), 9 * ESCALA), tope)

        if etiqueta == "divisa":
            # Dos lineas: la divisa grande y debajo el pais en pequeno, que es
            # lo unico que distingue a Ecuador de Panama cuando las dos son USD.
            divisa = (fila.get("currency") or "").upper()
            f_divisa = _encaja(peso_pais, divisa, cuerpo, hueco)
            d.text((x_nombre, y + int(alto_fila * 0.40)), divisa,
                   font=f_divisa, fill=TEXTO_PAIS, anchor="lm")

            pais = fila["name"].upper()
            f_pequeno = _encaja("semi", pais, max(int(cuerpo * 0.52), 6 * ESCALA), hueco)
            d.text((x_nombre, y + int(alto_fila * 0.72)), pais,
                   font=f_pequeno, fill=TEXTO_DIVISA, anchor="lm")
        else:
            texto = fila["name"] if etiqueta == "pais" else abrevia(fila["name"])
            f_nombre = _encaja(peso_pais, texto.upper(), cuerpo, hueco)
            d.text((x_nombre, y + alto_fila // 2), texto.upper(),
                   font=f_nombre, fill=TEXTO_PAIS, anchor="lm")

        y += alto_fila + ESPACIO


# Donde va el bloque de la tabla sobre una imagen subida, en pixeles de la
# imagen final (560x827). Es lo que coloca el editor; esto es el punto de
# partida.
#
# El ancho no llega a los bordes a proposito: a lo ancho del lienzo entero
# quedaba un vacio enorme entre el nombre del pais y su tasa. Con 340 el
# nombre y el numero quedan cerca, como en el arte de referencia.
POSICION_POR_DEFECTO = {
    "x": 110, "y": 215, "ancho": 340, "alto": 550, "letra": 100, "negrita": True,
    "etiqueta": "pais",
}


def clave_imagen(iso2: str, sentido: str = "envia") -> str:
    """Identifica una imagen: el pais y en que direccion se mira.

    Un mismo pais puede tener dos carteles distintos —uno de lo que envia y
    otro de lo que recibe— con su propio fondo y su propia colocacion.
    """
    base = (iso2 or "").lower()
    return base if sentido != "recibe" else f"{base}-recibe"


# ── Fondos por pais ──────────────────────────────────────────────────────────
#
# Un pais tiene VARIOS fondos, cada uno con su titulo, y uno activo: el normal
# de todo el ano, el de fiestas patrias, el de Halloween, el del Cyber. Se
# cambia el activo el dia que toca y se vuelve al normal despues, sin volver a
# subir nada.
#
# El indice vive en un JSON junto a las imagenes y no en la base a proposito:
# las imagenes ya estan en disco, y tener la mitad del dato en un sitio y la
# otra mitad en otro es como se acaba con carpetas llenas de huerfanos.

def _carpeta(clave: str) -> str:
    return os.path.join(FONDOS_SUBIDOS, clave)


def _ruta_indice(clave: str) -> str:
    return os.path.join(_carpeta(clave), "fondos.json")


def _leer_indice(clave: str) -> list:
    try:
        with open(_ruta_indice(clave), encoding="utf-8") as f:
            datos = json.load(f)
        return datos if isinstance(datos, list) else []
    except (OSError, ValueError):
        return []


def _escribir_indice(clave: str, lista: list) -> None:
    os.makedirs(_carpeta(clave), exist_ok=True)
    # `animada` no se guarda: se sabe mirando si esta el fichero animado en
    # disco. Guardarlo seria tener el mismo dato en dos sitios y que un dia no
    # coincidan.
    limpio = [{k: v for k, v in f.items() if k != "animada"} for f in lista]
    with open(_ruta_indice(clave), "w", encoding="utf-8") as f:
        json.dump(limpio, f, ensure_ascii=False)


def _adoptar_antigua(clave: str) -> list:
    """Rescata la imagen suelta de cuando solo habia una por pais.

    Antes se guardaba como <clave>.jpg y sin titulo. Se mueve dentro de la
    carpeta como una categoria mas para no perderla ni obligar a resubirla.
    """
    suelta = os.path.join(FONDOS_SUBIDOS, f"{clave}.jpg")
    if not os.path.exists(suelta):
        return []
    ident = uuid.uuid4().hex[:12]
    os.makedirs(_carpeta(clave), exist_ok=True)
    os.replace(suelta, os.path.join(_carpeta(clave), f"{ident}.jpg"))
    lista = [{"id": ident, "titulo": "Principal", "activa": True}]
    _escribir_indice(clave, lista)
    return lista


def listar_fondos(iso2: str, sentido: str = "envia") -> list:
    """Los fondos de ese cartel: id, titulo y cual esta activo."""
    if not iso2:
        return []
    clave = clave_imagen(iso2, sentido)
    lista = _leer_indice(clave) or _adoptar_antigua(clave)
    # Solo los que siguen teniendo su fichero: un borrado a mano en el servidor
    # no debe dejar una categoria que al usarla no pinta nada.
    #
    # `animada` dice si de esa se puede sacar video. Se calcula aqui y no se
    # guarda, asi que una imagen subida antes de que esto existiera tampoco
    # miente: si no hay fichero animado, no lo esta.
    return [
        {**f, "animada": bool(_ruta_anim(clave, f["id"]))}
        for f in lista if os.path.exists(_ruta_de(clave, f["id"]))
    ]


def _ruta_de(clave: str, ident: str) -> str:
    return os.path.join(_carpeta(clave), f"{ident}.jpg")


# El movimiento se guarda en uno de estos dos, nunca en los dos a la vez:
#
# - .mp4, que es lo normal. El GIF que se sube se recodifica en H.264 nada mas
#   llegar: un GIF de 15 MB se queda en uno o dos, con la misma pinta o mejor,
#   porque un GIF solo tiene 256 colores y eso es su techo. Se guarda al
#   tamano original, sin recortar: lo que se ahorra es el formato, no pixeles.
# - .gif, cuando la maquina no tiene ffmpeg y no hay con que recodificar, y en
#   los que se subieron antes de que esto existiera. Se siguen leyendo igual.

def _ruta_gif(clave: str, ident: str) -> str:
    """El original animado tal cual se subio, sin recodificar."""
    return os.path.join(_carpeta(clave), f"{ident}.gif")


def _ruta_mp4(clave: str, ident: str) -> str:
    """El animado ya recodificado, que es como se guarda desde ahora."""
    return os.path.join(_carpeta(clave), f"{ident}.mp4")


def _ruta_anim(clave: str, ident: str) -> str | None:
    """El movimiento de esa imagen, en el formato en que este guardado."""
    for ruta in (_ruta_mp4(clave, ident), _ruta_gif(clave, ident)):
        if os.path.exists(ruta):
            return ruta
    return None


def ruta_fondo(iso2: str, sentido: str = "envia") -> str | None:
    """Fichero del fondo ACTIVO, si lo hay."""
    if not iso2:
        return None
    clave = clave_imagen(iso2, sentido)
    fondos = listar_fondos(iso2, sentido)
    if not fondos:
        return None
    activo = next((f for f in fondos if f.get("activa")), fondos[0])
    return _ruta_de(clave, activo["id"])


def _animado_activo(iso2: str, sentido: str = "envia") -> dict | None:
    """El movimiento del fondo activo: su fichero, su cadencia y su largo.

    La cadencia y el numero de cuadros se anotaron al subirlo y viven en el
    indice. Se leen de ahi porque un MP4 no se puede preguntar sin ffprobe,
    que no viene con el ffmpeg que trae imageio.
    """
    if not iso2:
        return None
    clave = clave_imagen(iso2, sentido)
    fondos = listar_fondos(iso2, sentido)
    if not fondos:
        return None
    activo = next((f for f in fondos if f.get("activa")), fondos[0])
    ruta = _ruta_anim(clave, activo["id"])
    if not ruta:
        return None
    return {"ruta": ruta, "fps": activo.get("fps"), "cuadros": activo.get("cuadros")}


def guardar_fondo(iso2: str, datos: bytes, sentido: str = "envia",
                  titulo: str = "", fondo_id: str = None) -> dict:
    """Guarda una imagen, recortada a 560x827, como categoria de ese pais.

    Se guarda ya recortada para que lo que se ve en el editor y lo que sale al
    generar sean exactamente lo mismo.

    Si lo que llega se mueve —un GIF animado— se guardan las dos cosas: el
    primer fotograma como JPEG, que es lo que usa todo lo de siempre, y el
    original entero sin tocar, que es de donde sale el video.
    """
    img = Image.open(io.BytesIO(datos))
    animada = getattr(img, "n_frames", 1) > 1
    # Las fotos de movil vienen giradas con una etiqueta EXIF en vez de con los
    # pixeles girados; sin esto se guardan tumbadas.
    img = ImageOps.exif_transpose(img).convert("RGB")

    clave = clave_imagen(iso2, sentido)
    lista = listar_fondos(iso2, sentido)
    os.makedirs(_carpeta(clave), exist_ok=True)

    ident = fondo_id or uuid.uuid4().hex[:12]
    _cubre(img, ANCHO, ALTO).save(_ruta_de(clave, ident), "JPEG", quality=92)

    # Resubir cualquier cosa encima tiene que llevarse el movimiento anterior:
    # si no, se seguiria bajando el video de la imagen de antes.
    for viejo in (_ruta_gif(clave, ident), _ruta_mp4(clave, ident)):
        try:
            os.remove(viejo)
        except OSError:
            pass

    cadencia = cuantos = None
    if animada:
        cadencia, cuantos = _cadencia_del_gif(datos)
        programa = _ffmpeg()
        if programa:
            # Recodificado: pesa una fraccion y se ve igual o mejor. Sin
            # recortar ni encoger, al tamano que vino.
            _comprimir_animado(programa, datos, _ruta_mp4(clave, ident), cadencia)
        else:
            # Sin ffmpeg no hay con que recodificar: se guarda el GIF tal cual
            # y todo lo demas funciona igual, solo ocupa mas.
            with open(_ruta_gif(clave, ident), "wb") as f:
                f.write(datos)

    entrada = next((f for f in lista if f["id"] == ident), None)
    if entrada:
        if titulo:
            entrada["titulo"] = titulo[:60]
    else:
        entrada = {
            "id": ident,
            "titulo": (titulo or "Sin titulo")[:60],
            # La primera queda activa sola: subir una y que no se use no tiene
            # ninguna gracia.
            "activa": not lista,
        }
        lista.append(entrada)

    # La cadencia y el largo se anotan al subir porque despues no hay como
    # preguntarselo a un MP4 sin ffprobe. Se van si la imagen deja de moverse.
    entrada.pop("fps", None)
    entrada.pop("cuadros", None)
    if animada:
        entrada["fps"] = round(cadencia, 3)
        entrada["cuadros"] = cuantos

    _escribir_indice(clave, lista)
    return entrada


def activar_fondo(iso2: str, ident: str, sentido: str = "envia") -> bool:
    """Deja activo uno y apaga los demas: solo puede haber un fondo en uso."""
    clave = clave_imagen(iso2, sentido)
    lista = listar_fondos(iso2, sentido)
    if not any(f["id"] == ident for f in lista):
        return False
    for f in lista:
        f["activa"] = f["id"] == ident
    _escribir_indice(clave, lista)
    return True


def renombrar_fondo(iso2: str, ident: str, titulo: str, sentido: str = "envia") -> bool:
    clave = clave_imagen(iso2, sentido)
    lista = listar_fondos(iso2, sentido)
    entrada = next((f for f in lista if f["id"] == ident), None)
    if not entrada:
        return False
    entrada["titulo"] = (titulo or "Sin titulo")[:60]
    _escribir_indice(clave, lista)
    return True


def borrar_fondo(iso2: str, sentido: str = "envia", ident: str = None) -> bool:
    """Borra un fondo. Sin `ident`, borra el activo.

    Si el borrado era el que estaba en uso, pasa a estarlo el primero que
    quede: el cartel no puede quedarse sin fondo por un borrado.
    """
    clave = clave_imagen(iso2, sentido)
    lista = listar_fondos(iso2, sentido)
    if not lista:
        return False

    if not ident:
        ident = next((f["id"] for f in lista if f.get("activa")), lista[0]["id"])

    entrada = next((f for f in lista if f["id"] == ident), None)
    if not entrada:
        return False

    for fichero in (_ruta_de(clave, ident), _ruta_gif(clave, ident),
                    _ruta_mp4(clave, ident)):
        try:
            os.remove(fichero)
        except OSError:
            pass

    quedan = [f for f in lista if f["id"] != ident]
    if entrada.get("activa") and quedan:
        quedan[0]["activa"] = True
    _escribir_indice(clave, quedan)
    return True


def generar(origen: dict, filas: list[dict], posicion: dict | None = None,
            sentido: str = "envia") -> bytes:
    """PNG con una fila por destino: bandera, pais y a cuanto se le envia.

    `origen` es {name, iso2, currency}; cada fila, {name, iso2, currency,
    tasa}, donde la tasa ya lleva descontada la comision de esa ruta.

    Si hay imagen subida para el pais, se usa tal cual y solo se le dibuja la
    tabla encima, en `posicion`. Si no, se arma entera aqui.
    """
    subida = ruta_fondo(origen.get("iso2", ""), sentido)
    if subida:
        img = Image.open(subida).convert("RGB")
        if img.size != (ANCHO, ALTO):
            img = img.resize((ANCHO, ALTO), Image.LANCZOS)
        p = {**POSICION_POR_DEFECTO, **(posicion or {})}
        # El editor trabaja en pixeles de la imagen final y aqui se dibuja al
        # doble, asi que todo se multiplica por la escala.
        izq = int(p["x"]) * ESCALA
        arriba = int(p["y"]) * ESCALA
        _dibuja_filas(img, ImageDraw.Draw(img), filas,
                      izq, arriba,
                      izq + int(p["ancho"]) * ESCALA,
                      arriba + int(p["alto"]) * ESCALA,
                      letra=int(p.get("letra") or 100) / 100,
                      negrita=p.get("negrita", True) is not False,
                      etiqueta=p.get("etiqueta") or "pais")
        return _a_tamano_final(img)

    img = _lienzo_de_fondo(origen).convert("RGB")
    d = ImageDraw.Draw(img)
    arriba = _cabecera(img, d, origen)
    abajo = _pie(d) - int(12 * ESCALA)
    _dibuja_filas(img, d, filas, MARGEN, arriba, ANCHO - MARGEN, abajo)
    return _a_tamano_final(img)


# ── Cartel animado ───────────────────────────────────────────────────────────
#
# Si el fondo que se subio era un GIF animado, el cartel se puede bajar en
# video: la tabla de tasas se dibuja UNA vez y se pega sobre cada fotograma.
#
# Sale en MP4 y no en GIF a proposito. Un GIF solo admite 256 colores, asi que
# una foto con degradados sale a bandas, y a este tamano pesa varias veces mas
# que el video. WhatsApp e Instagram se tragan el MP4 directo. Si no hubiera
# ffmpeg en la maquina, se cae al GIF, que es lo que Pillow sabe escribir solo.

# El alto va en par porque H.264 no admite dimensiones impares, y 827 lo es.
# Se escala ese pixel en vez de rellenar con una franja negra: estirar un
# pixel no se ve y una franja si.
ANCHO_VIDEO, ALTO_VIDEO = ANCHO_FINAL, ALTO_FINAL + 1

# Un GIF corto manda un video de medio segundo, que en un estado de WhatsApp
# no se ve. Se repite el bucle hasta llegar a esto.
DURACION_MINIMA = 4.0
# Tope de fotogramas que se escriben, contando las repeticiones: un GIF de 400
# cuadros tardaria mas en codificarse que lo que nadie espera una descarga.
MAX_CUADROS = 300
# Tope para el GIF de reserva, que se arma entero en memoria.
MAX_CUADROS_GIF = 80


def _ffmpeg() -> str | None:
    """Donde esta ffmpeg: el del sistema, o el que trae imageio-ffmpeg."""
    import shutil

    propio = shutil.which("ffmpeg")
    if propio:
        return propio
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def _capa_tabla(filas: list[dict], posicion: dict | None) -> Image.Image:
    """La tabla de tasas sola, con el fondo transparente.

    Se dibuja al doble, igual que el cartel quieto, y se reduce al tamano del
    video: a tamano final el texto directo sale con los bordes sucios.
    """
    capa = Image.new("RGBA", (ANCHO, ALTO), (0, 0, 0, 0))
    p = {**POSICION_POR_DEFECTO, **(posicion or {})}
    izq = int(p["x"]) * ESCALA
    arriba = int(p["y"]) * ESCALA
    _dibuja_filas(capa, ImageDraw.Draw(capa), filas,
                  izq, arriba,
                  izq + int(p["ancho"]) * ESCALA,
                  arriba + int(p["alto"]) * ESCALA,
                  letra=int(p.get("letra") or 100) / 100,
                  negrita=p.get("negrita", True) is not False,
                  etiqueta=p.get("etiqueta") or "pais")
    return capa.resize((ANCHO_VIDEO, ALTO_VIDEO), Image.LANCZOS)


def _comprimir_animado(programa: str, datos: bytes, destino: str, fps: float) -> None:
    """Pasa el GIF recien subido a H.264, al mismo tamano que vino.

    Es lo que se guarda en disco. Un GIF repite la paleta y los pixeles de
    cada cuadro y no sabe mirar al cuadro anterior; H.264 si, y por eso cabe
    en una fraccion. No se pierde nada visible: el GIF ya venia con 256
    colores, que es su techo, y crf 20 queda por encima de eso.

    Si algo fallara, se deja el GIF tal cual en su sitio: mejor ocupar de mas
    que quedarse sin el movimiento.
    """
    import subprocess
    import tempfile

    entrada = tempfile.NamedTemporaryFile(suffix=".gif", delete=False)
    try:
        entrada.write(datos)
        entrada.close()
        orden = [
            programa, "-y", "-loglevel", "error",
            "-i", entrada.name,
            # H.264 no admite lados impares y un GIF puede traerlos.
            "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-r", f"{fps:.3f}",
            # veryfast y no medium: medido con un GIF de 150 cuadros a
            # 1120x1654, medium tardaba 16 s y dejaba 4,95 MB, y veryfast
            # tarda 6,6 s y deja 4,79. Diez segundos de espera en la subida
            # por 160 KB no valen la pena.
            "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            destino,
        ]
        hecho = subprocess.run(orden, capture_output=True, timeout=300)
        if hecho.returncode != 0 or not os.path.exists(destino):
            raise RuntimeError(hecho.stderr.decode("utf-8", "replace")[:300])
    except Exception:
        log.exception("[tasas] no se pudo comprimir el fondo animado; se guarda el GIF")
        try:
            os.remove(destino)
        except OSError:
            pass
        with open(destino.replace(".mp4", ".gif"), "wb") as f:
            f.write(datos)
    finally:
        try:
            os.remove(entrada.name)
        except OSError:
            pass


def _cadencia_del_gif(datos: bytes) -> tuple[float, int]:
    """Cuadros por segundo y cuantos cuadros trae el GIF que se acaba de subir.

    El video va a cadencia fija y un GIF puede traer una espera distinta en
    cada cuadro. Se usa la media: un GIF de tiempos muy desiguales queda algo
    mas suelto, y es lo unico que se pierde.
    """
    from PIL import ImageSequence

    esperas = []
    with Image.open(io.BytesIO(datos)) as animado:
        for cuadro in ImageSequence.Iterator(animado):
            esperas.append(cuadro.info.get("duration") or animado.info.get("duration") or 100)
    if not esperas:
        return 10.0, 0
    media = sum(esperas) / len(esperas)
    fps = 1000.0 / max(media, 20)          # una espera de 0 ms seria division por cero
    return min(max(fps, 5.0), 30.0), len(esperas)


def _cadencia_del_fichero(ruta: str) -> tuple[float, int]:
    """Lo mismo, leyendo un GIF ya guardado.

    Hace falta para los fondos que se subieron antes de que la cadencia se
    anotara en el indice. Un MP4 no pasa por aqui: el suyo esta anotado.
    """
    with open(ruta, "rb") as f:
        return _cadencia_del_gif(f.read())


def _cuadros_del_fondo(ruta: str, capa: Image.Image):
    """Cada fotograma del fondo animado, ya recortado y con la tabla encima.

    De un MP4 los saca ffmpeg, que ademas recorta y escala por el camino —en C
    y de una pasada—, asi que aqui solo queda pegar la tabla. De un GIF los
    saca Pillow, que es lo unico que hay cuando no existe ffmpeg.

    El recorte es el mismo que el de la imagen quieta, `_cubre`: llenar sin
    deformar y dejar el corte un tercio por arriba, para que el video y el PNG
    encuadren la foto igual.
    """
    programa = _ffmpeg() if ruta.endswith(".mp4") else None
    if programa:
        yield from _cuadros_con_ffmpeg(programa, ruta, capa)
        return

    from PIL import ImageSequence

    with Image.open(ruta) as animado:
        for cuadro in ImageSequence.Iterator(animado):
            fondo = _cubre(cuadro.convert("RGB"), ANCHO_VIDEO, ALTO_VIDEO)
            yield Image.alpha_composite(fondo.convert("RGBA"), capa).convert("RGB")


def _cuadros_con_ffmpeg(programa: str, ruta: str, capa: Image.Image):
    """Los fotogramas en crudo, ya al tamano del video."""
    import subprocess

    # Mismo encuadre que `_cubre`: agrandar hasta cubrir y cortar centrado a lo
    # ancho y a un tercio por arriba.
    filtro = (
        f"scale={ANCHO_VIDEO}:{ALTO_VIDEO}:force_original_aspect_ratio=increase,"
        f"crop={ANCHO_VIDEO}:{ALTO_VIDEO}:(iw-{ANCHO_VIDEO})/2:(ih-{ALTO_VIDEO})/3"
    )
    orden = [programa, "-loglevel", "error", "-i", ruta, "-vf", filtro,
             "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    proceso = subprocess.Popen(orden, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL)
    tam = ANCHO_VIDEO * ALTO_VIDEO * 3
    try:
        while True:
            crudo = proceso.stdout.read(tam)
            if len(crudo) < tam:
                break
            fondo = Image.frombytes("RGB", (ANCHO_VIDEO, ALTO_VIDEO), crudo)
            yield Image.alpha_composite(fondo.convert("RGBA"), capa).convert("RGB")
    finally:
        try:
            proceso.stdout.close()
        except OSError:
            pass
        if proceso.poll() is None:
            proceso.kill()
        proceso.wait(timeout=10)


def generar_video(origen: dict, filas: list[dict], posicion: dict | None = None,
                  sentido: str = "envia") -> tuple[bytes, str]:
    """El cartel en movimiento. Devuelve (bytes, extension): mp4, o gif.

    Pide que el fondo activo del pais se haya subido animado; si no, no hay
    nada que mover y se avisa en vez de devolver un video de un solo cuadro.
    """
    animado = _animado_activo(origen.get("iso2", ""), sentido)
    if not animado:
        raise ValueError("Ese cartel no tiene un fondo animado: sube un GIF")

    ruta = animado["ruta"]
    fps, cuantos = animado["fps"], animado["cuadros"]
    if not fps or not cuantos:
        # Subido antes de que la cadencia se anotara: se mira el fichero.
        fps, cuantos = _cadencia_del_fichero(ruta)
    if not cuantos:
        raise ValueError("Ese fondo no tiene fotogramas que se puedan leer")

    capa = _capa_tabla(filas, posicion)

    # Vueltas al bucle hasta llegar al minimo, sin pasarse del tope.
    vueltas = max(1, int((DURACION_MINIMA * fps) // cuantos) + 1)
    vueltas = min(vueltas, max(1, MAX_CUADROS // cuantos))

    programa = _ffmpeg()
    if programa:
        return _a_mp4(programa, ruta, capa, fps, vueltas), "mp4"
    return _a_gif(ruta, capa, vueltas, fps), "gif"


def _a_mp4(programa: str, ruta: str, capa: Image.Image,
           fps: float, vueltas: int) -> bytes:
    """Codifica en H.264 pasandole los fotogramas en crudo por la entrada.

    Se escriben uno a uno y no se guardan todos: a este tamano cada fotograma
    ocupa 1,4 MB en memoria, y trescientos serian medio giga.
    """
    import subprocess
    import tempfile

    salida = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
    salida.close()
    orden = [
        programa, "-y", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{ANCHO_VIDEO}x{ALTO_VIDEO}", "-r", f"{fps:.3f}",
        "-i", "-",
        "-an",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        # yuv420p y faststart: lo que hace falta para que se vea en moviles y
        # empiece a reproducirse sin bajar el fichero entero.
        "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        salida.name,
    ]
    proceso = subprocess.Popen(orden, stdin=subprocess.PIPE,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        escritos = 0
        for _ in range(vueltas):
            for cuadro in _cuadros_del_fondo(ruta, capa):
                if escritos >= MAX_CUADROS:
                    break
                proceso.stdin.write(cuadro.tobytes())
                escritos += 1
        # Cerrar la entrada a mano y esperar, en vez de `communicate`: ese
        # vuelve a cerrar stdin y revienta con "flush of closed file".
        proceso.stdin.close()
        fallo = proceso.stderr.read()      # con -loglevel error cabe de sobra
        proceso.wait(timeout=180)
        if proceso.returncode != 0:
            raise RuntimeError((fallo or b"").decode("utf-8", "replace")[:300] or "ffmpeg fallo")
        with open(salida.name, "rb") as f:
            return f.read()
    except BrokenPipeError:
        # ffmpeg se murio a mitad: su error dice por que, el nuestro no.
        fallo = proceso.stderr.read()
        raise RuntimeError((fallo or b"").decode("utf-8", "replace")[:300] or "ffmpeg fallo")
    finally:
        if proceso.poll() is None:
            proceso.kill()
        try:
            os.remove(salida.name)
        except OSError:
            pass


def _a_gif(ruta: str, capa: Image.Image, vueltas: int, fps: float) -> bytes:
    """Reserva para cuando no hay ffmpeg. Se arma entero en memoria."""
    cuadros = []
    for _ in range(max(1, min(vueltas, 2))):
        for cuadro in _cuadros_del_fondo(ruta, capa):
            if len(cuadros) >= MAX_CUADROS_GIF:
                break
            cuadros.append(cuadro.convert("P", palette=Image.ADAPTIVE, colors=256))
    if not cuadros:
        raise ValueError("Ese fondo no tiene fotogramas que se puedan leer")

    # Espera igual para todos, sacada de la cadencia: la de cada cuadro se
    # perdio al recortarlos, y un GIF de tiempos desiguales ya se promediaba.
    espera = max(int(round(1000 / max(fps, 1))), 20)
    buffer = io.BytesIO()
    cuadros[0].save(buffer, "GIF", save_all=True, append_images=cuadros[1:],
                    duration=espera, loop=0, optimize=True, disposal=2)
    return buffer.getvalue()
