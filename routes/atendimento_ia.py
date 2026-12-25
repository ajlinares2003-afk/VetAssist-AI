"""
routers/atendimento_ia.py

Receita médica e solicitação de exames sugeridas pela IA a partir do parecer do
Copiloto Clínico (tela de Atendimentos).

Princípios de segurança (a IA é APOIO; quem prescreve é o veterinário):
  - A IA devolve a dose em mg/kg e a concentração do produto; a CONTA (mg totais,
    mL, fração de comprimido) é feita aqui, em Python, nunca pela IA.
  - Sem peso informado não se calcula dose (o sistema avisa em vez de chutar).
  - Medicamentos sabidamente perigosos para a espécie são removidos e informados.
  - Medicamentos possivelmente controlados recebem aviso.
  - Espécie exótica sem dose bem estabelecida: a IA deve deixar a dose em aberto.

Lembre de registrar no main.py:  app.include_router(atendimento_ia.router)
"""
import logging
import math
import os
import re
import unicodedata
import uuid
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from database import get_db
from models.animais import Animal
from services.barragem_sanitaria import detectar_doenca_oficial, doenca_do_parecer
from services.ia_service import IAIndisponivelError, gerar_json
from services.security import exigir_perfil
from services.texto_clinico import corrigir_siglas

# Prazo por chamada à IA (receita, exames, análise). O padrão do ia_service é 20 s, curto para
# prompts longos: o Gemini devolvia 504 DEADLINE_EXCEEDED e a resposta vinha do fallback.
TIMEOUT_ATENDIMENTO_SEGUNDOS = int(os.getenv("IA_TIMEOUT_ATENDIMENTO", "60"))

logger = logging.getLogger("vetassist.atendimento_ia")

router = APIRouter(prefix="/atendimento-ia", tags=["Atendimento (receita e exames com IA)"])

PERFIS_CLINICOS = ["ADMIN", "VETERINARIO"]

# --------------------------------------------------------------------------- #
# Tabelas de apoio
# --------------------------------------------------------------------------- #
TIPO_USO_ROTULO = {
    "HUMANO": "Venda em Farmácia ou Drogaria",
    "VETERINARIO": "Uso Veterinário (Pet Shop / Agropecuária)",
    "CLINICA": "Uso Clínico (aplicação na clínica)",
    "A_CONFIRMAR": "Disponibilidade a confirmar",
}

FREQUENCIA_ROTULO = {
    24: "A cada 24 horas (SID)",
    12: "A cada 12 horas (BID)",
    8: "A cada 8 horas (TID)",
    6: "A cada 6 horas (QID)",
}

# Princípios ativos que NÃO entram na receita automática, por grupo de espécie.
PROIBIDOS_POR_GRUPO = {
    "felino": ("paracetamol", "acetaminofeno", "permetrina", "ibuprofeno", "naproxeno"),
    "canino": ("paracetamol", "acetaminofeno", "ibuprofeno", "naproxeno"),
    "outro": ("paracetamol", "acetaminofeno", "ibuprofeno", "naproxeno"),
}

# Possivelmente sujeitos a controle especial (Portaria SVS/MS 344/98). Só um aviso:
# a lista vigente deve ser conferida pelo veterinário.
POSSIVELMENTE_CONTROLADOS = (
    "tramadol", "morfina", "metadona", "fentanil", "codeina", "petidina", "meperidina",
    "buprenorfina", "oxicodona", "hidromorfona", "remifentanil", "sufentanil", "alfentanil",
    "tapentadol", "cetamina", "ketamina", "tiletamina", "zolazepam", "diazepam", "midazolam",
    "clonazepam", "alprazolam", "lorazepam", "clorazepato", "fenobarbital", "pentobarbital",
    "amitriptilina", "clomipramina", "fluoxetina", "sertralina", "paroxetina", "carbamazepina",
)

# Fármacos sem eficácia por via ORAL na espécie: o item oral é removido e o veterinário decide.
ORAL_INEFICAZ_POR_GRUPO = {
    "canino": {
        "buprenorfina": "por via oral deglutida a buprenorfina tem baixa biodisponibilidade em cães",
    },
}

# Plausibilidade de apresentação/volume (só alerta; quem decide é o veterinário). Cães e gatos.
LIMITE_VOLUME_ORAL_ML = 10.0
LIMITE_VOLUME_INJETAVEL_ML = 5.0
MAX_DIAS_CLINICA = 3        # aplicação na clínica por mais dias que isso pede confirmação
# Opioides injetáveis aplicados na clínica: no máximo 2 aplicações (fase aguda); o resto é analgesia domiciliar.
OPIOIDES_CLINICA = ("buprenorf", "morfina", "metadona", "fentanil", "butorfanol", "meperidina", "tramadol")
MAX_APLICACOES_OPIOIDE_CLINICA = 2
MAX_EXAMES = 7                # exames sugeridos por atendimento (o veterinário remove com o X o que achar excessivo)
MAX_EXAMES_CHECKUP = 8        # quando o tutor pede check-up preventivo
_SAIS_E_LIGACOES = {"cloridrato", "sulfato", "citrato", "tartarato", "maleato", "sodica", "sodico", "fosfato", "acetato", "succinato", "mesilato", "besilato", "para", "uso", "oral"}
MAX_DIAS_CONTROLADO = 7     # controlado por mais dias que isso pede confirmação

ANTIMICROBIANOS = (
    "amoxicilina", "ampicilina", "penicilina", "clavulan", "cefalexina", "cefadroxila", "cefovecina",
    "cefpodoxima", "ceftiofur", "enrofloxacino", "marbofloxacino", "ciprofloxacino", "pradofloxacino",
    "orbifloxacino", "doxiciclina", "tetraciclina", "oxitetraciclina", "metronidazol", "clindamicina",
    "lincomicina", "azitromicina", "claritromicina", "gentamicina", "amicacina", "sulfadiazina",
    "trimetoprima", "florfenicol", "rifampicina", "tilosina", "eritromicina",
)

# Princípios ativos cuja lista na Portaria SVS/MS 344/98 é conhecida: corrige a IA quando ela erra a lista.
# Confira sempre a norma vigente (as listas são atualizadas).
LISTA_CONHECIDA = {"buprenorfina": "A1", "morfina": "A1", "metadona": "A1", "fentanil": "A1",
                   "petidina": "A1", "meperidina": "A1"}

# Quadros reprodutivos em cães que exigem triagem de Brucella canis (zoonose).
MARCADORES_REPRODUCAO = ("epididim", "orquite", "piospermia", "infertilidade", "falha de concepcao",
                         "falhas de concepcao", "aborto", "abortamento")

# Guarda-corpo determinístico: o que o prompt proíbe, o código também impõe.
AINES = (
    "meloxicam", "carprofeno", "firocoxibe", "cetoprofeno", "flunixina", "flunixin", "piroxicam",
    "tenoxicam", "diclofenaco", "nimesulida", "robenacoxibe", "etodolaco", "ketoprofeno",
)
CORTICOIDES = (
    "prednisolona", "prednisona", "dexametasona", "betametasona", "metilprednisolona",
    "triancinolona", "hidrocortisona", "deflazacorte",
)
# Penicilinas, lincosamidas e cefalosporinas: enterotoxemia por via ORAL em lagomorfos e roedores.
ANTIBIOTICOS_RISCO_ORAL_ROEDORES = (
    "amoxicilina", "ampicilina", "penicilina", "clavulan", "clindamicina", "lincomicina",
    "cefalexina", "cefadroxila", "cefovecina", "cefpodoxima", "ceftiofur", "cefalosporina",
)
RADICAIS_LAGOMORFO_ROEDOR = (
    "coelh", "lagomorf", "oryctolagus", "porquinh", "cobaia", "cavia", "chinchila",
    "hamster", "gerbil", "jerbo", "roedor", "rato", "camundong", "esquilo",
)
# Contexto em que AINE é proibido (intoxicação aguda, desidratação grave, falência renal/hepática).
MARCADORES_CONTRAINDICACAO_AINE = (
    "intoxicacao", "envenenamento", "desidratacao grave", "desidratacao severa",
    "insuficiencia renal", "falencia renal", "doenca renal", "insuficiencia hepatica",
    "falencia hepatica", "hepatopatia",
)

# Suplementos e itens sabidamente SEM controle especial: a IA às vezes os marca como controlados por engano.
# Só vale se o nome não contiver também um princípio ativo controlado.
NAO_CONTROLADOS = (
    "probiotico", "simbiotico", "prebiotico", "enterococcus", "lactobacillus", "bifidobacterium", "saccharomyces",
    "esmectita", "diosmectita", "caulim", "caolim", "vitamina", "suplemento", "polivitaminico", "omega", "ringer",
    "cloreto de sodio", "soro fisiologico", "glicose", "eletrolit", "pasta oral", "sucralfato", "omeprazol",
)


def _isento_controle(nome_n: str) -> bool:
    return (any(t in nome_n for t in NAO_CONTROLADOS)
            and not any(c in nome_n for c in POSSIVELMENTE_CONTROLADOS)
            and not any(k in nome_n for k in LISTA_CONHECIDA))


LISTAS_CONTROLE = {"A1", "A2", "A3", "B1", "B2", "C1", "C2", "C3", "C4", "C5"}

# Marcadores usados para guardar recomendações e quantidade dentro de item_prescricao.observacoes,
# sem exigir novas colunas. O histórico separa de volta; em outras telas o texto continua legível.
SEP_QUANTIDADE = "\n\nQuantidade: "
SEP_RECOMENDACOES = "\n\nRecomendações adicionais: "

_UNIDADES_EXT = ["zero", "um", "dois", "três", "quatro", "cinco", "seis", "sete", "oito", "nove", "dez",
                 "onze", "doze", "treze", "quatorze", "quinze", "dezesseis", "dezessete", "dezoito", "dezenove"]
_DEZENAS_EXT = ["", "", "vinte", "trinta", "quarenta", "cinquenta", "sessenta", "setenta", "oitenta", "noventa"]
_CENTENAS_EXT = ["", "cento", "duzentos", "trezentos", "quatrocentos", "quinhentos", "seiscentos",
                 "setecentos", "oitocentos", "novecentos"]


def _extenso(n: int) -> str:
    """Número por extenso (receituário de controle especial pede a quantidade em algarismos e por extenso)."""
    if n < 20:
        return _UNIDADES_EXT[n]
    if n < 100:
        d, u = divmod(n, 10)
        return _DEZENAS_EXT[d] + (f" e {_UNIDADES_EXT[u]}" if u else "")
    if n == 100:
        return "cem"
    if n < 1000:
        c, r = divmod(n, 100)
        return _CENTENAS_EXT[c] + (f" e {_extenso(r)}" if r else "")
    return str(n)


def _verdadeiro(valor) -> bool:
    return valor is True or str(valor).strip().lower() in ("true", "sim", "1")


def _lista_controle_valida(valor) -> Optional[str]:
    lista = str(valor or "").strip().upper().replace(" ", "")
    return lista if lista in LISTAS_CONTROLE else None


def _empacotar_observacoes(observacoes, recomendacoes, quantidade) -> Optional[str]:
    base = str(observacoes or "").strip()
    if quantidade and str(quantidade).strip():
        base += SEP_QUANTIDADE + str(quantidade).strip()[:200]
    rec = str(recomendacoes or "").strip()
    if rec:
        orcamento = 1000 - len(base) - len(SEP_RECOMENDACOES)   # cabe em colunas de 1000 caracteres
        if orcamento > 0:
            base += SEP_RECOMENDACOES + rec[:orcamento]
    return base or None


def _desempacotar_observacoes(texto) -> dict:
    texto = str(texto or "")
    recomendacoes = quantidade = ""
    if SEP_RECOMENDACOES in texto:
        texto, recomendacoes = texto.split(SEP_RECOMENDACOES, 1)
    if SEP_QUANTIDADE in texto:
        texto, quantidade = texto.split(SEP_QUANTIDADE, 1)
    return {"observacoes": texto.strip(), "recomendacoes": recomendacoes.strip(), "quantidade": quantidade.strip()}


def _quantidade_total(dose, peso, conc_valor, conc_unidade, freq_horas, dias, clinica: bool = False) -> Optional[str]:
    """Quantidade a dispensar para o tratamento completo (só quando há dados para calcular)."""
    conc, h, d = _numero(conc_valor), _numero(freq_horas), _numero(dias)
    if clinica and h is None:   # aplicação na clínica sem frequência definida ("conforme orientação"): conta 1 aplicação
        h, d = 24.0, 1.0
    if dose is None or peso is None or conc is None or h is None or d is None:
        return None
    tomadas = max(1, math.ceil(d * 24 / h))
    por_tomada_mg = dose * peso
    if clinica:   # aplicado na clínica: a "quantidade" é o número de aplicações e o volume, não um frasco
        if conc_unidade != "mg/mL":
            return None
        vol = por_tomada_mg / conc
        ext = {1: "uma", 2: "duas"}.get(tomadas, _extenso(tomadas))
        # curto de propósito: o campo de cobrança é estreito; a dose por aplicação já está no campo Dose
        return f"{tomadas} ({ext}) {'aplicação' if tomadas == 1 else 'aplicações'} · total {_fmt(vol * tomadas)} mL"
    if conc_unidade == "mg/mL":
        total_ml = por_tomada_mg / conc * tomadas
        return f"1 (um) frasco — volume do tratamento completo ≈ {_fmt(total_ml)} mL"
    if conc_unidade in ("mg/comprimido", "mg/cápsula"):
        unidade = "comprimido" if conc_unidade == "mg/comprimido" else "cápsula"
        if conc_unidade == "mg/cápsula":   # cápsula não se fraciona: unidades inteiras
            por_tomada = max(1, int(por_tomada_mg / conc + 0.5))
        else:
            por_tomada = round(por_tomada_mg / conc * 4) / 4
        if por_tomada <= 0:
            return None
        n = math.ceil(por_tomada * tomadas)
        return f"{n} ({_extenso(n)}) {unidade if n == 1 else unidade + 's'} de {_fmt(conc)} mg"
    return None


RADICAIS_FELINO = (
    "gat", "felin", "felis", "caracal", "lince", "leopard", "jaguar", "onca",
    "puma", "leao", "tigre", "ocelot", "pantera", "guepardo", "serval",
)
RADICAIS_CANINO = ("cao", "caes", "cachorr", "canin", "canis", "lobo")

UNIDADES_CONCENTRACAO = {
    "mg/ml": "mg/mL", "mg/comprimido": "mg/comprimido", "mg/capsula": "mg/cápsula",
}

DOSE_MAXIMA_MG_KG = 100.0   # trava de sanidade contra erro grosseiro da IA
# Exceções: bolus de glicose na hipoglicemia usa 0,5 a 1 g/kg (500 a 1000 mg/kg), acima da trava geral.
DOSE_MAXIMA_ESPECIFICA = {"dextrose": 1000.0, "glicose": 1000.0, "acetilcisteina": 150.0}   # NAC: ataque de 140 mg/kg
BOLUS_GLICOSE_MG_KG = (250.0, 500.0)   # protocolo adotado: 0,25 a 0,5 g/kg (1 a 2 mL/kg de dextrose a 25%)

# Faixas de dose por tomada (mg/kg) usadas SÓ para alertar, nunca para alterar a dose.
# Comece pequena e amplie com o formulário da clínica (Plumb's etc.). Confira antes de confiar.
FAIXAS_DOSE_REFERENCIA = {
    "omeprazol": (0.5, 1.0),
    "maropitant": (1.0, 2.0),
}
# Dose DIÁRIA total (mg/kg/dia) para cães, só para alertar. Carprofeno: 4,4 mg/kg/dia (2,2 mg/kg a cada 12 h
# ou 4,4 mg/kg a cada 24 h). Confira sempre o formulário/bula.
CONCENTRACOES_USUAIS = {"buprenorfina": (0.3,), "acetilcisteina": (100.0,)}   # NAC injetável usual: 100 mg/mL (300 mg/3 mL)
FAIXAS_DOSE_DIARIA_REFERENCIA = {"carprofeno": (4.0, 4.8)}
PESO_MAXIMO_KG = 1500.0


# --------------------------------------------------------------------------- #
# Modelos de entrada
# --------------------------------------------------------------------------- #
class ContextoClinico(BaseModel):
    """Dados do atendimento. Espécie/raça são relidos do banco quando há animal_id."""
    consulta_id: Optional[int] = None
    animal_id: Optional[int] = None
    especie: Optional[str] = Field(None, max_length=120)
    raca: Optional[str] = Field(None, max_length=120)
    idade: Optional[str] = Field(None, max_length=60)
    peso: Optional[float] = Field(None, gt=0, le=PESO_MAXIMO_KG)
    queixa_principal: Optional[str] = Field(None, max_length=4000)
    sintomas: Optional[str] = Field(None, max_length=4000)
    exame_fisico: Optional[str] = Field(None, max_length=4000)
    suspeita_diagnostica: Optional[str] = Field(None, max_length=1000)
    parecer_copiloto: Optional[str] = Field(None, max_length=12000)
    temperatura: Optional[str] = Field(None, max_length=20)
    frequencia_cardiaca: Optional[str] = Field(None, max_length=20)
    frequencia_respiratoria: Optional[str] = Field(None, max_length=20)
    tpc_segundos: Optional[str] = Field(None, max_length=20)
    mucosas: Optional[str] = Field(None, max_length=60)
    exames_anexados: Optional[str] = Field(None, max_length=1000)
    solicitar_exames_preventivos: bool = False


class ItemReceita(BaseModel):
    medicamento: str = Field(..., min_length=1, max_length=300)
    dosagem: Optional[str] = Field(None, max_length=500)
    frequencia: Optional[str] = Field(None, max_length=200)
    duracao: Optional[str] = Field(None, max_length=200)
    tipo_uso: Optional[str] = Field(None, max_length=100)
    observacoes: Optional[str] = Field(None, max_length=1000)
    recomendacoes: Optional[str] = Field(None, max_length=800)
    quantidade: Optional[str] = Field(None, max_length=200)


class MedicamentoAnalise(BaseModel):
    medicamento: str = Field(..., min_length=1, max_length=300)
    dosagem: Optional[str] = Field(None, max_length=500)
    frequencia: Optional[str] = Field(None, max_length=200)
    duracao: Optional[str] = Field(None, max_length=200)


class AnaliseMedicamentos(ContextoClinico):
    """Contexto do caso + a lista completa de medicamentos da receita (para considerar interações)."""
    medicamentos: List[MedicamentoAnalise] = Field(..., min_length=1, max_length=12)


class ReceitaSalvar(BaseModel):
    consulta_id: int
    observacoes: Optional[str] = Field(None, max_length=2000)
    itens: List[ItemReceita] = Field(..., min_length=1, max_length=20)


# --------------------------------------------------------------------------- #
# Utilidades
# --------------------------------------------------------------------------- #
def _norm(texto) -> str:
    """minúsculas, sem acento, só letras/números separados por espaço."""
    if not texto:
        return ""
    sem = unicodedata.normalize("NFKD", str(texto).lower())
    sem = "".join(c for c in sem if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9/]+", " ", sem).strip()


def _grupo_animal(*descricoes) -> str:
    """felino / canino / outro, a partir de espécie, sub-espécie, raça e nome científico."""
    palavras = _norm(" ".join(str(d) for d in descricoes if d)).split()
    if any(p.startswith(RADICAIS_FELINO) for p in palavras):
        return "felino"
    if any(p.startswith(RADICAIS_CANINO) for p in palavras):
        return "canino"
    return "outro"


def _fmt(numero: float, casas: int = 2) -> str:
    """Número no padrão brasileiro, sem zeros sobrando (2,5 / 0,4 / 12).
    Abaixo de 1 usa 3 casas: com 2, uma dose de 0,015 mg/kg era exibida como '0,01' (e o cálculo usava 0,015)."""
    if casas == 2 and abs(numero) < 1:
        casas = 3
    texto = f"{numero:.{casas}f}".rstrip("0").rstrip(".")
    return texto.replace(".", ",")


def _fracao_comprimido(n: float) -> str:
    """Arredonda para 1/4 e escreve: 1/4, 1/2, 3/4, 1, 1 1/4..."""
    quartos = round(n * 4)
    inteiro, resto = divmod(quartos, 4)
    fracao = {0: "", 1: "1/4", 2: "1/2", 3: "3/4"}[resto]
    return " ".join(p for p in (str(inteiro) if inteiro else "", fracao) if p) or "0"


def _numero(valor) -> Optional[float]:
    """Converte para float positivo; devolve None se inválido."""
    try:
        n = float(str(valor).replace(",", "."))
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _frequencia_texto(horas) -> str:
    h = _numero(horas)
    if h is None or h > 168:
        return "Conforme orientação do veterinário"
    h = int(round(h))
    return FREQUENCIA_ROTULO.get(h, f"A cada {h} horas")


def _duracao_texto(dias) -> str:
    d = _numero(dias)
    if d is None or d > 120:
        return "Conforme orientação do veterinário"
    d = int(round(d))
    return "Por 1 dia" if d == 1 else f"Por {d} dias"


def _calcular_dosagem(dose_mg_kg, peso, conc_valor, conc_unidade, alertas, nome):
    """
    Monta o texto da dosagem. Toda a aritmética é feita aqui.
    Ex.: '25 mg/kg (625 mg por tomada ≈ 1,25 mL)'.
    """
    if peso is None:
        alertas.append(
            f"{nome}: peso não informado, a dose total não foi calculada. "
            "Informe o peso do paciente e gere a receita de novo."
        )
        return f"{_fmt(dose_mg_kg)} mg/kg (calcular com o peso do paciente)"

    total_mg = dose_mg_kg * peso
    texto = f"{_fmt(dose_mg_kg)} mg/kg ({_fmt(total_mg)} mg por tomada"

    conc = _numero(conc_valor)
    if conc and conc_unidade == "mg/mL":
        texto += f" ≈ {_fmt(total_mg / conc)} mL"
    elif conc and conc_unidade in ("mg/comprimido", "mg/cápsula"):
        unidade = "comprimido" if conc_unidade == "mg/comprimido" else "cápsula"
        n = total_mg / conc
        if conc_unidade == "mg/cápsula":   # cápsula não se fraciona: unidades inteiras
            n_cap = max(1, int(n + 0.5))
            dado = n_cap * conc
            texto += f" ≈ {n_cap} cápsula{'s' if n_cap > 1 else ''} de {_fmt(conc)} mg"
            if abs(dado - total_mg) / total_mg > 0.20:
                alertas.append(
                    f"{nome}: a cápsula não se fraciona; {n_cap} cápsula(s) = {_fmt(dado)} mg, diferente da dose "
                    f"calculada ({_fmt(total_mg)} mg) em mais de 20%. Avalie outra apresentação ou manipulação."
                )
            return texto + ")"
        if round(n * 4) == 0:
            texto += f" < 1/4 de {unidade} de {_fmt(conc)} mg"
            alertas.append(
                f"{nome}: dose menor que 1/4 de {unidade}. Considere outra apresentação "
                "ou manipulação."
            )
        else:
            dado = round(n * 4) / 4 * conc
            frac = _fracao_comprimido(n)
            prep = f"{unidade}s" if round(n * 4) > 4 else f"de {unidade}"
            texto += f" ≈ {frac} {prep} de {_fmt(conc)} mg"
            if abs(dado - total_mg) / total_mg > 0.20:
                alertas.append(
                    f"{nome}: o fracionamento ({_fmt(dado)} mg) difere mais de 20% da dose "
                    f"calculada ({_fmt(total_mg)} mg). Avalie outra apresentação ou manipulação."
                )
    return texto + ")"


def _concentracao_da_apresentacao(apresentacao: str):
    """Quando a IA não preenche concentracao_valor/unidade, tenta ler da apresentação
    ('Cápsula 20 mg', 'comprimido 1,5 mg', 'solução 0,3 mg/mL'). Devolve (valor, unidade) ou None."""
    # O número é lido do texto original: _norm troca a vírgula decimal por espaço ('1,5' viraria '15').
    t = _norm(apresentacao)
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*mg(?:\s*/\s*(ml|g|comprimido|capsula|cápsula))?",
                  str(apresentacao or "").lower())
    if not m:
        return None
    valor = m.group(1).replace(",", ".")
    sufixo = _norm(m.group(2)) if m.group(2) else None
    if sufixo == "g":                       # pomadas/géis (mg/g) não entram no cálculo de dose
        return None
    if sufixo == "ml":
        return valor, "mg/mL"
    if sufixo in ("comprimido", "capsula"):
        return valor, UNIDADES_CONCENTRACAO[f"mg/{sufixo}"]
    if re.search(r"\bcaps(ula|ulas)?\b", t):
        return valor, "mg/cápsula"
    if re.search(r"\b(comprimido|comprimidos|comp|tablet|tablete|tabletes|tabs?|cpr|cp)\b", t):
        return valor, "mg/comprimido"
    if re.search(r"\b(solucao|suspensao|injecao|injetavel|gotas|xarope)\b", t):
        return None                         # líquido sem 'mg/mL' explícito: ambíguo, não adivinhar
    return None


def _roedor_ou_lagomorfo(*descricoes) -> bool:
    palavras = _norm(" ".join(str(d) for d in descricoes if d)).split()
    return any(p.startswith(RADICAIS_LAGOMORFO_ROEDOR) for p in palavras)


# --------------------------------------------------------------------------- #
# Contexto de RETORNO: o que já foi pedido/feito antes (para a IA não repetir exames)
# --------------------------------------------------------------------------- #
JANELA_RETORNO_DIAS = 45

_TAGS_EXAME = (
    ("angiotomografia", ("angiotomograf", "angio tomograf")),
    ("hemograma", ("hemograma", "eritrograma", "leucograma")),
    ("bioquimica", ("bioquim", "perfil renal", "perfil hepatic", "alt ", "creatinina", "ureia", "fosfatase", "albumina")),
    ("amonia", ("amonia",)),
    ("acidos_biliares", ("acidos biliares", "acido biliar", "bile acid")),
    ("urinalise", ("urinalise", "urinalalise", "urina tipo", "eas ", "exame de urina", "urina rotina")),
    ("coagulograma", ("coagul", "ttpa", "aptt", "protrombina")),
    ("usg_abdominal", ("ultrassonografia abdominal", "ultrassom abdominal", "usg abdominal", "ultrassonografia com doppler",
                       "ultrassonografia abdominal com doppler", "doppler")),
    ("rx_abdominal", ("radiografia abdominal", "raio x abdominal", "rx abdominal")),
    ("glicemia", ("glicemia", "glicose")),
)


def _chave_exame(nome: str) -> str:
    """Etiqueta canônica do exame (nomes diferentes do mesmo exame -> mesma chave)."""
    n = f" {_norm(nome)} "
    for tag, termos in _TAGS_EXAME:
        if any(t in n for t in termos):
            return tag
    return n.strip()


def _ultimo_pedido_de_exames(db: Session, consulta_id: int) -> Optional[dict]:
    """Exames já solicitados neste atendimento, somando todos os lotes: o que já foi pedido não é pedido de novo.
    (Quando o exame não tem resultado no parecer, ele continua pendente: ver _feitos_no_retorno.)"""
    rows = db.execute(text(
        "select nome_exame, data_solicitacao from public.solicitacao_exame where consulta_id = :c order by id"),
        {"c": consulta_id}).mappings().all()
    if not rows:
        return None
    nomes = list(dict.fromkeys(r["nome_exame"] for r in rows if r["nome_exame"]))
    return {"data": str(rows[-1]["data_solicitacao"])[:10], "exames": nomes}


def _contexto_retorno(db: Session, consulta_id: Optional[int], animal_id: Optional[int]) -> Optional[dict]:
    """Retorno/reavaliação: já houve pedido de exames neste atendimento OU atendimento anterior do mesmo animal
    (até JANELA_RETORNO_DIAS dias). Nunca interrompe o fluxo: em qualquer falha devolve None."""
    if not consulta_id:
        return None
    try:
        proprio = _ultimo_pedido_de_exames(db, consulta_id)
        anterior = None
        if animal_id:
            ant = db.execute(text(
                "select c.id, c.codigo, c.data_consulta, c.queixa_principal, c.suspeita_diagnostica "
                "from public.consulta c where c.animal_id = :a and c.id < :id "
                "  and c.data_consulta >= now() - make_interval(days => :d) order by c.id desc limit 1"),
                {"a": animal_id, "id": consulta_id, "d": JANELA_RETORNO_DIAS}).mappings().first()
            if ant:
                anterior = {"codigo": ant["codigo"], "data": str(ant["data_consulta"])[:10],
                            "queixa": _cortar_texto(str(ant["queixa_principal"] or ""), 300),
                            "suspeita": _cortar_texto(str(ant["suspeita_diagnostica"] or ""), 200),
                            "pedido": _ultimo_pedido_de_exames(db, ant["id"])}
        if not proprio and not anterior:
            return None
        return {"proprio": proprio, "anterior": anterior}
    except Exception as exc:   # noqa: BLE001
        logger.warning("contexto de retorno indisponível: %s", exc)
        try:
            db.rollback()
        except Exception:   # noqa: BLE001
            pass
        return None


def _exames_ja_pedidos(d: dict) -> list:
    """Nomes dos exames do último pedido (do atendimento; senão, do atendimento anterior)."""
    r = d.get("retorno_ctx") or {}
    if r.get("proprio") and r["proprio"].get("exames"):
        return list(r["proprio"]["exames"])
    ant = r.get("anterior") or {}
    return list((ant.get("pedido") or {}).get("exames") or [])


def _texto_retorno(d: dict) -> str:
    r = d.get("retorno_ctx")
    if not r:
        return ""
    linhas = ["- RETORNO / REAVALIAÇÃO: este paciente já tem exames solicitados antes."]
    if r.get("proprio"):
        linhas.append(f"  Neste atendimento, último pedido em {r['proprio']['data']}: " + "; ".join(r["proprio"]["exames"]))
    ant = r.get("anterior")
    if ant:
        linhas.append(f"  Atendimento anterior {ant.get('codigo') or ''} em {ant['data']} (queixa: {ant.get('queixa') or '-'}; "
                      f"suspeita: {ant.get('suspeita') or '-'})")
        if ant.get("pedido"):
            linhas.append("  Exames pedidos nele: " + "; ".join(ant["pedido"]["exames"]))
    if d.get("exames_anexados"):
        linhas.append("  Há laudos anexados agora: os exames pedidos antes já foram REALIZADOS e seus resultados estão no parecer.")
    return "\n".join(linhas) + "\n"


_RESULTADO_NO_PARECER = {
    "angiotomografia": r"angiotomograf[^.;]{0,120}\b(achad|observ|evidenc|mostr|revel|demonstr|compativ|sugestiv|descrev|relat)",
    "coagulograma": r"(coagulograma|coagulacao|protrombina|ttpa|aptt|\btp\b)[^.;]{0,80}\b(\d|prolongad|alterad|normal|reduzid|aumentad|encurtad|dentro|sem altera)",
    "coagulacao": r"(coagulograma|coagulacao|protrombina|ttpa|aptt|\btp\b)[^.;]{0,80}\b(\d|prolongad|alterad|normal|reduzid|aumentad|encurtad|dentro|sem altera)",
    "glicemia": r"glicemia|glicose",
}


def _feitos_no_retorno(d: dict) -> set:
    """Exames do pedido anterior que o laudo anexado realmente cobre. Um exame só conta como feito se o
    resultado aparece no parecer; pedido anterior sem resultado no parecer continua pendente."""
    base = _norm(str(d.get("parecer_copiloto") or ""))
    feitos = set()
    for n in _exames_ja_pedidos(d):
        k = _chave_exame(n)
        padrao = _RESULTADO_NO_PARECER.get(k)
        if padrao and not re.search(padrao, base):
            continue
        feitos.add(k)
    return feitos


def _remover_exames_ja_realizados(exames: list, d: dict) -> tuple:
    """Com laudo anexado em um retorno, tira da sugestão os exames do último pedido (mesma etiqueta canônica).
    Devolve (lista filtrada, nomes retirados). Sem anexo ou sem pedido anterior, não mexe em nada."""
    if not d.get("exames_anexados"):
        return exames, []
    feitos = _feitos_no_retorno(d)
    if not feitos:
        return exames, []
    ficam, tirados = [], []
    for e in exames:
        (tirados if _chave_exame(e["nome"]) in feitos else ficam).append(e)
    return ficam, [e["nome"] for e in tirados]



def _carregar_contexto(db: Session, ctx: ContextoClinico) -> dict:
    """Junta o que veio da tela com o cadastro do animal (o cadastro manda na espécie/raça)."""
    dados = ctx.model_dump()
    animal = db.query(Animal).filter(Animal.id == ctx.animal_id).first() if ctx.animal_id else None
    if ctx.animal_id and not animal:
        raise HTTPException(status_code=404, detail="Paciente (animal) não encontrado.")

    dados.update({"nome_cientifico": None, "sub_especie": None, "porte": None,
                  "sexo": None, "castrado": None})
    if animal:
        for campo in ("especie", "sub_especie", "raca", "porte", "sexo", "castrado", "nome_cientifico"):
            valor = getattr(animal, campo, None)
            if valor not in (None, ""):
                dados[campo] = valor
        if dados.get("peso") is None:
            dados["peso"] = _numero(getattr(animal, "peso", None))
        if not dados.get("idade") and getattr(animal, "idade", None) not in (None, ""):
            dados["idade"] = str(animal.idade)

    dados["grupo"] = _grupo_animal(
        dados.get("especie"), dados.get("sub_especie"), dados.get("raca"), dados.get("nome_cientifico")
    )
    if not dados.get("exames_anexados") and ctx.consulta_id:
        try:
            nomes_lau = [r[0] for r in db.execute(text("select nome_original from public.consulta_anexo "
                                                       "where consulta_id = :c order by id"),
                                                  {"c": ctx.consulta_id}).all() if r[0]]
        except Exception:  # noqa: BLE001
            db.rollback()
            nomes_lau = []
        if nomes_lau:
            dados["exames_anexados"] = ", ".join(nomes_lau)
    dados["retorno_ctx"] = _contexto_retorno(db, ctx.consulta_id, ctx.animal_id)
    return dados


def _exigir_parecer(d: dict) -> None:
    if not (d.get("suspeita_diagnostica") or d.get("parecer_copiloto")):
        raise HTTPException(
            status_code=422,
            detail="Execute a análise do Copiloto Clínico antes: a sugestão parte do parecer da IA.",
        )


def _texto_do_caso(d: dict) -> str:
    """Bloco de texto com o caso, igual para receita e exames."""
    vitais = (
        f"Temp={d.get('temperatura') or 'não aferida'} °C; FC={d.get('frequencia_cardiaca') or 'não aferida'} bpm; "
        f"FR={d.get('frequencia_respiratoria') or 'não aferida'} ir/min; "
        f"TPC (tempo de preenchimento capilar)={d.get('tpc_segundos') or 'não aferido'} s; Mucosas={d.get('mucosas') or 'não informadas'}"
    )
    peso = f"{_fmt(d['peso'])} kg" if d.get("peso") else "NÃO INFORMADO"
    return (
        f"- Espécie: {d.get('especie') or 'não informada'} | Nome científico: {d.get('nome_cientifico') or 'não informado'}"
        f" | Raça: {d.get('raca') or 'SRD'} | Porte: {d.get('porte') or 'não informado'}\n"
        f"- Sexo: {d.get('sexo') or 'não informado'} | Castrado: {d.get('castrado') or 'não informado'}"
        f" | Idade: {d.get('idade') or 'não informada'} | Peso: {peso}\n"
        f"- Queixa principal: {d.get('queixa_principal') or '-'}\n"
        f"- Sintomas: {d.get('sintomas') or '-'}\n"
        f"- Exame físico: {d.get('exame_fisico') or '-'}\n"
        f"- Sinais vitais: {vitais}\n"
        f"- Exames já anexados: {d.get('exames_anexados') or 'nenhum'}\n"
        f"{_texto_retorno(d)}"
        f"- Suspeita diagnóstica: {d.get('suspeita_diagnostica') or '-'}\n"
        f"- Parecer do Copiloto Clínico:\n{d.get('parecer_copiloto') or '-'}"
    )


def _erro_ia(exc: IAIndisponivelError):
    logger.warning("IA indisponível no atendimento: %s | %s", exc, getattr(exc, "tentativas", None))
    raise HTTPException(
        status_code=503,
        detail="A IA está indisponível no momento. Tente novamente em instantes "
               "ou verifique as Configurações de IA.",
    )


# --------------------------------------------------------------------------- #
# Receita
# --------------------------------------------------------------------------- #
_VIAS_NAO_ORAIS = ("subcut", "intraven", "intramus", "injet", "topic", "oftalm", "otolog",
                   "cutane", "transdermic", "retal", "inalat")
_VIAS_NAO_ORAIS_SIGLAS = {"sc", "sq", "iv", "im", "io"}
_VIAS_TOPICAS = ("topic", "oftalm", "otolog", "cutane", "transdermic", "inalat")


def _via_oral(via: str) -> bool:
    """Na dúvida (via vazia ou 'a definir') trata como oral: é o lado seguro."""
    tokens = _norm(via).split()
    return not any(t.startswith(_VIAS_NAO_ORAIS) or t in _VIAS_NAO_ORAIS_SIGLAS for t in tokens)


def _via_sistemica(via: str) -> bool:
    return not any(t.startswith(_VIAS_TOPICAS) for t in _norm(via).split())


def _validar_estrutura_receita(dados: dict) -> dict:
    if not isinstance(dados.get("medicamentos"), list):
        raise ValueError("JSON sem a lista 'medicamentos'.")
    return dados


def _aine_condicionado_a_exame(texto: str) -> bool:
    """True se o parecer condiciona o AINE ao resultado de exame renal/hepático (ex.: 'após a confirmação das
    funções renal e hepática íntegras, o carprofeno...', 'avalie a função renal antes de iniciar AINE')."""
    nomes = ("aine", "anti inflam", "carprofeno", "meloxicam", "firocoxibe", "cetoprofeno", "flunixina", "piroxicam")
    for frase in re.split(r"[.;\n]", str(texto or "")):
        f = _norm(frase)
        if not any(n in f for n in nomes):
            continue
        if (re.search(r"\b(apos|antes|ate|se|caso|quando|somente|desde que)\b", f)
                and re.search(r"(fun\w* (renal|hepat)|bioquimic|creatinin|ureia)", f)
                and re.search(r"(confirm|permit|integr|normal|adequad|resultado|antes de (iniciar|usar|instituir|prescrever|administrar)|avali)", f)):
            return True
    return False


_CUE_CONFIRMACAO = re.compile(
    r"((se|caso|quando)\s+(for\s+|ser\s+|estiver\s+|vier\s+a\s+ser\s+)?confirmad"
    r"|(apos|depois d[aeo]|ate)\s+(a\s+|o\s+)?(confirma|resultado|diagnostico confirmad)"
    r"|aguardar\s+(a\s+)?confirma|somente\s+(apos|com)\s+(a\s+)?confirma|apenas\s+(apos|com)\s+(a\s+)?confirma"
    r"|confirmado\s+o\s+diagnostico"
    r"|(se|caso|quando)\s+(houver|haja|ha)\s+[a-z ]{0,40}confirmad)"
)


def _condicionado_a_confirmacao(texto: str, nome_n: str) -> bool:
    """True se o parecer só indica o medicamento DEPOIS de confirmar o diagnóstico (ex.: 'Conduta terapêutica
    (se confirmado): iniciar trilostano', 'após a confirmação, iniciar X'). A condição vale quando aparece na
    própria frase ANTES do nome do fármaco, ou no título (linha terminada em ':') da lista onde ele está."""
    base = (nome_n.split() or [""])[0]
    base = base[:7] if len(base) >= 7 else base
    if len(base) < 4:
        return False
    linhas = str(texto or "").split("\n")
    for i, linha in enumerate(linhas):
        for frase in re.split(r"[.;]", linha):
            f = _norm(frase)
            pos = f.find(base)
            if pos < 0:
                continue
            if any(m.end() <= pos for m in _CUE_CONFIRMACAO.finditer(f)):
                return True
            # título da lista: sobe até 8 linhas procurando a linha de cabeçalho (termina em ':')
            for j in range(i - 1, max(i - 9, -1), -1):
                anterior = linhas[j].strip()
                if not anterior:
                    break
                if anterior.endswith(":"):
                    if _CUE_CONFIRMACAO.search(_norm(anterior)):
                        return True
                    break
    return False


_CUE_CONDICIONAL = re.compile(
    r"\b(se|caso|quando)\s+(o\s+paciente\s+|houver\s+|haja\s+|ha\s+)?"
    r"(houver|haja|apresentar|apresente|ocorrer|ocorra|persistir|persista|necessari|necessario|precisar|preciso|indicad)"
)


def _analgesico_condicional_sem_dor(texto_caso: str, nome_n: str) -> bool:
    """True se o parecer cita o opioide/controlado só de forma condicional ('analgesia (se houver dor moderada a
    grave): buprenorfina ...') e os dados do paciente (queixa, sintomas, exame físico) não descrevem dor."""
    pal = [w for w in nome_n.split() if w not in _SAIS_E_LIGACOES and len(w) >= 4]
    base = (pal[0] if pal else "")[:7]
    if len(base) < 4:
        return False
    texto = str(texto_caso or "")
    corte = texto.find("- Parecer do Copiloto")
    dados, parecer = (texto[:corte], texto[corte:]) if corte >= 0 else ("", texto)
    if re.search(r"dor|algia|dolor|desconforto|analges", _norm(dados)):
        return False
    achou = False
    for linha in parecer.split("\n"):
        for frase in re.split(r"[.;]", linha):
            f = _norm(frase)
            pos = f.find(base)
            if pos < 0:
                continue
            achou = True
            if not any(m.end() <= pos for m in _CUE_CONDICIONAL.finditer(f)):
                return False   # pelo menos uma citação sem condição: mantém
    return achou


def _cortar_texto(texto: str, limite: int) -> str:
    """Corta no fim da última frase (ou palavra) que cabe no limite, sem deixar palavra pela metade."""
    if len(texto) <= limite:
        return texto
    corte = texto[:limite]
    fim = max(corte.rfind(". "), corte.rfind("; "))
    if fim >= limite * 0.5:
        return corte[:fim + 1]
    return corte.rsplit(" ", 1)[0].rstrip(",;:") + "…"


def _suspeita_hipoglicemia(texto_caso: str, suspeita: str = "") -> bool:
    """Hipoglicemia como suspeita do caso, ou parecer que indica bolus de dextrose/glicose."""
    if re.search(r"hipoglic", _norm(suspeita)):
        return True
    return bool(re.search(r"(dextrose|glicose)[^.\n]{0,80}bolus|bolus[^.\n]{0,80}(dextrose|glicose)", _norm(texto_caso)))


# --------------------------------------------------------------------------- #
# Plano inicial para cão estável com dermatopatia pruriginosa: não espera os exames para dar alívio.
# Antiparasitário sistêmico de amplo espectro (pulga, sarna, demodicose) + banho antisséptico. Antipruriginoso e
# antibiótico ficam CONDICIONADOS ao raspado/citologia (que saem na própria consulta), só como aviso.
# --------------------------------------------------------------------------- #
_DERMATO_GATILHO = ("dermatite", "piodermite", "prurid", "coceira", "escabiose", "sarna", "demodic", "pulga")
_DERMATO_EXCLUI = ("instavel", "choque", "politrauma", "convuls", "epilep", "sepse", "gestante", "prenhe",
                   "lactante", "esporotric", "leishmani")
_ISOXAZOLINAS = ("nexgard", "simparic", "bravecto", "credeli", "fluralaner", "afoxolaner", "sarolaner", "lotilaner")
# NexGard Spectra (afoxolaner + milbemicina), 1 comprimido mastigável por faixa de peso, a cada 30 dias
_SPECTRA_FAIXAS = ((2.0, 3.5, "2 a 3,5 kg"), (3.5, 7.5, "3,6 a 7,5 kg"), (7.5, 15.0, "7,6 a 15 kg"),
                   (15.0, 30.0, "15,1 a 30 kg"), (30.0, 60.0, "30,1 a 60 kg"))


def _plano_dermato_canino(grupo: str, peso, texto_caso: str, suspeita: str, itens: list) -> tuple:
    """Devolve (itens_novos, alertas_novos); ([], []) quando o caso não se enquadra."""
    if grupo != "canino":
        return [], []
    tn = _norm(f"{suspeita} {texto_caso}")
    if not any(g in tn for g in _DERMATO_GATILHO) or any(e in tn for e in _DERMATO_EXCLUI):
        return [], []
    try:
        kg = float(peso)
    except (TypeError, ValueError):
        return [], ["Plano dermatológico não calculado: informe o peso do paciente."]
    nomes = " ".join(_norm(i.get("medicamento")) for i in itens)
    novos, alertas = [], []
    if not any(x in nomes for x in _ISOXAZOLINAS):
        faixa = next((f for f in _SPECTRA_FAIXAS if f[0] < kg <= f[1] or (f[0] == 2.0 and kg == 2.0)), None)
        if faixa:
            novos.append({
                "medicamento": f"NexGard Spectra ({faixa[2]}) — afoxolaner + milbemicina oxima",
                "dosagem": f"1 comprimido mastigável (faixa {faixa[2]}), via oral",
                "frequencia": "Dose única, repetir a cada 30 dias",
                "duracao": "Sarna/demodicose: ao menos 2 a 3 doses mensais; reavaliar",
                "tipo_uso": "VETERINARIO", "tipo_uso_rotulo": TIPO_USO_ROTULO["VETERINARIO"],
                "observacoes": "Antiparasitário sistêmico de amplo espectro (pulga, carrapato, sarna e demodicose). Dar junto ou após a refeição.",
                "controlado": False, "lista_controle": None,
                "recomendacoes": "Associar controle ambiental contra pulgas. Confira a faixa de peso na embalagem.",
                "quantidade": "1 comprimido mastigável",
            })
        else:
            alertas.append(f"Antiparasitário sistêmico: peso de {_fmt(kg)} kg fora das faixas do NexGard Spectra (2 a 60 kg). Defina o produto e a dose manualmente.")
    if not any(x in nomes for x in ("clorexidina", "shampoo", "xampu")):
        novos.append({
            "medicamento": "Shampoo de clorexidina 2% a 4%",
            "dosagem": "Banho terapêutico: massagear na pele molhada e deixar agir por 10 minutos antes de enxaguar",
            "frequencia": "2 a 3 vezes por semana",
            "duracao": "2 a 4 semanas; reavaliar",
            "tipo_uso": "VETERINARIO", "tipo_uso_rotulo": TIPO_USO_ROTULO["VETERINARIO"],
            "observacoes": "Antisséptico para a piodermite superficial. Enxaguar bem e evitar olhos e mucosas.",
            "controlado": False, "lista_controle": None, "recomendacoes": "", "quantidade": "1 frasco",
        })
    comp = max(0.5, round(kg * 0.5 / 5.4 * 2) / 2)
    real = comp * 5.4 / kg
    ajuste = "" if 0.36 <= real <= 0.66 else " Fora da faixa de 0,4 a 0,6 mg/kg com a apresentação de 5,4 mg: considere outra apresentação."
    txt_comp = f"{comp:g}".replace(".", ",")
    alertas.append(
        f"Antipruriginoso (oclacitinib, cães acima de 12 meses; ex.: Apoquel 5,4 mg): 0,4 a 0,6 mg/kg a cada 12 h por até 14 dias, "
        f"depois 1 vez ao dia. Para {_fmt(kg)} kg: ≈ {txt_comp} comprimido(s) de 5,4 mg (≈ {_fmt(round(real, 2))} mg/kg). "
        f"Iniciar somente se o raspado for negativo para ácaros e a citologia não mostrar infecção ativa; inclua manualmente se julgar adequado.{ajuste}"
    )
    alertas.append(
        "Antibiótico sistêmico só se a citologia mostrar bactérias; cultura com antibiograma se não houver resposta ao tratamento "
        "ou se houver suspeita de resistência. Citologia, raspado e tricograma podem ser feitos na consulta, com resultado na hora."
    )
    return novos, alertas


# --------------------------------------------------------------------------- #
# Intoxicação por paracetamol (cão/gato): antídoto com o protocolo completo, calculado pelo peso.
# Acetilcisteína: ataque 140 mg/kg e manutenção 70 mg/kg a cada 6 h, 7 aplicações (36 a 48 h), IV lento diluída.
# Substitui o que a IA tenha escrito para a acetilcisteína (dose/frequência variam entre as respostas).
# --------------------------------------------------------------------------- #
_PARACETAMOL = re.compile(r"paracetamol|acetaminofeno|tylenol")
_INGESTAO = re.compile(r"\b(dei|deu|dado|dada|ingeriu|ingerir|ingestao|tomou|comeu|engoliu|administr\w*|toxic\w*|intoxica\w*)\b")
ACETILCISTEINA_CONC_MG_ML = 100.0   # ampola injetável 100 mg/mL (confira a concentração do frasco)


def _antidoto_paracetamol(grupo: str, peso, texto_caso: str, suspeita: str, itens: list) -> tuple:
    """Devolve (itens_sem_acetilcisteina_da_IA + itens_do_protocolo, alertas). Sem o caso, devolve (itens, [])."""
    if grupo not in ("canino", "felino"):
        return itens, []
    m = re.search(r"- Queixa principal: ([^\n]*)", texto_caso or "")
    queixa = _norm(m.group(1)) if m else ""
    sus = _norm(suspeita)
    caso = bool(
        (_PARACETAMOL.search(sus) and _INGESTAO.search(sus))
        or (_PARACETAMOL.search(queixa) and _INGESTAO.search(queixa))
    )
    if not caso:
        return itens, []
    try:
        kg = float(peso)
    except (TypeError, ValueError):
        return itens, ["Intoxicação por paracetamol: informe o peso para calcular o antídoto (acetilcisteína 140 mg/kg de ataque e 70 mg/kg a cada 6 h, 7 aplicações)."]
    if kg <= 0:
        return itens, []
    conc = ACETILCISTEINA_CONC_MG_ML
    mg_ataque, mg_manut = 140.0 * kg, 70.0 * kg
    v_ataque, v_manut = mg_ataque / conc, mg_manut / conc
    restantes = [i for i in itens if "acetilcistein" not in _norm(i.get("medicamento"))]
    base = {"tipo_uso": "CLINICA", "tipo_uso_rotulo": TIPO_USO_ROTULO["CLINICA"], "controlado": False,
            "lista_controle": None, "recomendacoes": ""}
    novos = [
        {**base,
         "medicamento": "Acetilcisteína solução injetável 100 mg/mL — dose de ataque",
         "dosagem": f"140 mg/kg ({_fmt(round(mg_ataque))} mg ≈ {_fmt(round(v_ataque, 2))} mL), via intravenosa lenta",
         "frequencia": "Dose única (ataque)", "duracao": "1ª aplicação",
         "observacoes": "Diluir em NaCl 0,9% (cerca de 1:3) e administrar IV lenta em 15 a 20 minutos, com filtro quando disponível. Confira a concentração do frasco.",
         "quantidade": f"1 (uma) aplicação · total {_fmt(round(v_ataque, 2))} mL"},
        {**base,
         "medicamento": "Acetilcisteína solução injetável 100 mg/mL — manutenção",
         "dosagem": f"70 mg/kg ({_fmt(round(mg_manut))} mg ≈ {_fmt(round(v_manut, 2))} mL), via intravenosa lenta",
         "frequencia": "A cada 6 horas (QID)", "duracao": "7 aplicações (36 a 48 horas)",
         "observacoes": "Mesma diluição e velocidade do ataque. Reavaliar metemoglobinemia, hemograma (corpúsculos de Heinz) e enzimas hepáticas.",
         "quantidade": f"7 (sete) aplicações · total {_fmt(round(v_manut * 7, 2))} mL"},
    ]
    alertas = [
        "Intoxicação por paracetamol: antídoto = acetilcisteína 140 mg/kg de ataque e 70 mg/kg a cada 6 h por 7 aplicações (36 a 48 h), "
        "calculado pelo peso e com concentração de 100 mg/mL. Substituiu o esquema sugerido pela IA; confirme o protocolo e a concentração do frasco.",
        "Internação recomendada: monitorar oxigenação, metemoglobinemia, hemólise e função hepática. Em gatos, evitar AINEs e dipirona.",
    ]
    return restantes + novos, alertas


def _montar_receita(dados: dict, peso: Optional[float], grupo: str,
                    sensivel_oral: bool = False, texto_caso: str = "", suspeita: str = "") -> dict:
    """Valida cada medicamento sugerido, calcula a dose e aplica as travas de segurança."""
    itens, alertas = [], []
    vistos = set()
    proibidos = PROIBIDOS_POR_GRUPO.get(grupo, PROIBIDOS_POR_GRUPO["outro"])
    caso_n = _norm(texto_caso)
    caso_contraindica_aine = any(m in caso_n for m in MARCADORES_CONTRAINDICACAO_AINE)
    aine_condicionado = _aine_condicionado_a_exame(texto_caso)
    meta = []  # (nome normalizado, via sistêmica?) em paralelo a `itens`
    # Brucelose canina suspeita: antimicrobiano antes da colheita (sorologia/PCR/cultura) pode mascarar o
    # diagnóstico, e o tratamento é decisão do veterinário após a confirmação.
    aguardar_exames = grupo == "canino" and "brucel" in _norm(suspeita)

    lista_meds = list(dados["medicamentos"])
    if grupo in ("canino", "felino") and _suspeita_hipoglicemia(texto_caso, suspeita) and not any(
            isinstance(m, dict) and re.search(r"dextrose|glicose|glucose", _norm(m.get("nome"))) for m in lista_meds):
        # hipoglicemia suspeita e a IA não incluiu o bolus: entra o item padrão (protocolo 0,25 a 0,5 g/kg a 25%)
        lista_meds.insert(0, {
            "nome": "Dextrose", "apresentacao": "solução injetável 25% (dextrose 50% diluída 1:1)",
            "concentracao_valor": 250, "concentracao_unidade": "mg/mL", "via": "intravenosa",
            "dose_mg_kg": BOLUS_GLICOSE_MG_KG[0], "frequencia_horas": None, "duracao_dias": 1,
            "disponibilidade": "CLINICA", "controlado": False,
        })
    # Intoxicação por paracetamol (acetaminofeno): protocolo da acetilcisteína = ataque 140 mg/kg + manutenção
    # 70 mg/kg a cada 6 h (7 aplicações). Substitui o que a IA sugeriu (dose e nº de aplicações variam muito).
    _tn_int = _norm(f"{suspeita} {texto_caso}")
    if (peso and re.search(r"paracetamol|acetaminofen|tylenol", _tn_int) and "intoxic" in _tn_int):
        lista_meds = [m for m in lista_meds if not (isinstance(m, dict) and "acetilcisteina" in _norm(m.get("nome")))]
        _base_nac = {"apresentacao": "solução injetável", "concentracao_valor": 100, "concentracao_unidade": "mg/mL",
                     "via": "intravenosa", "disponibilidade": "CLINICA", "controlado": False}
        lista_meds = [
            {**_base_nac, "nome": "Acetilcisteína (dose de ataque)", "dose_mg_kg": 140, "frequencia_horas": None, "duracao_dias": 1},
            {**_base_nac, "nome": "Acetilcisteína (manutenção)", "dose_mg_kg": 70, "frequencia_horas": 6, "duracao_dias": 1.75},
        ] + lista_meds
        alertas.append("Acetilcisteína: protocolo padrão na intoxicação por paracetamol (ataque 140 mg/kg, depois 70 mg/kg a cada 6 h, "
                       "7 aplicações). Confirme com o seu protocolo e a concentração do produto (usual: 100 mg/mL).")

    for bruto in lista_meds[:12]:
        if not isinstance(bruto, dict):
            continue
        nome = str(bruto.get("nome") or "").strip()[:150]
        if not nome:
            continue
        nome_n = _norm(nome)
        if "lactulose" in nome_n:
            # Lactulose é medida em mL/kg: a dose em mg/kg que a IA eventualmente informa não se aplica
            # e não pode descartar o item (antes, um valor fora da faixa mg/kg derrubava a lactulose da receita).
            bruto["dose_mg_kg"] = None

        if any(p in nome_n for p in proibidos):
            alertas.append(
                f"{nome}: removido por segurança (risco conhecido para esta espécie). "
                "O veterinário pode incluir manualmente, se julgar adequado."
            )
            continue
        via_bruta = str(bruto.get("via") or "")
        motivo_oral = next((m for p_, m in ORAL_INEFICAZ_POR_GRUPO.get(grupo, {}).items() if p_ in nome_n), None)
        if motivo_oral and _via_oral(via_bruta):
            alertas.append(
                f"{nome}: item oral removido por segurança ({motivo_oral}). Indique aplicação parenteral "
                "(SC/IM/IV) na clínica ou outro analgésico; o veterinário pode incluir manualmente, se julgar adequado."
            )
            continue
        if sensivel_oral and _via_oral(via_bruta) \
                and any(p in nome_n for p in ANTIBIOTICOS_RISCO_ORAL_ROEDORES):
            alertas.append(
                f"{nome}: removido por segurança (penicilina, lincosamida e cefalosporina por via oral "
                "causam enterotoxemia em coelhos, roedores e cobaias). "
                "O veterinário pode incluir manualmente, se julgar adequado."
            )
            continue
        if aguardar_exames and any(a in nome_n for a in ANTIMICROBIANOS):
            alertas.append(
                f"{nome}: antimicrobiano não incluído porque a suspeita é brucelose canina. Antibiótico antes da "
                "colheita de sangue/sêmen pode comprometer sorologia, PCR e cultura, e o protocolo (fármacos e "
                "duração) deve ser definido pelo veterinário após a confirmação. Inclua manualmente, se julgar adequado."
            )
            continue
        sistemica = _via_sistemica(via_bruta)
        if sistemica and aine_condicionado and any(p in nome_n for p in AINES):
            alertas.append(
                f"{nome}: não incluído porque o parecer condiciona o AINE ao resultado da função renal/hepática, "
                "que ainda não foi avaliada. Inclua manualmente após os exames, se julgar adequado."
            )
            continue
        if sistemica and caso_contraindica_aine and any(p in nome_n for p in AINES):
            alertas.append(
                f"{nome}: AINE removido por segurança (o caso menciona intoxicação, desidratação grave "
                "ou comprometimento renal/hepático). O veterinário pode incluir manualmente, se julgar adequado."
            )
            continue
        # bolus de glicose na hipoglicemia suspeita: a "confirmação" é a glicemia capilar à beira do leito (imediata),
        # não um exame de laboratório pendente; a trava de "tratamento só após confirmação" não se aplica.
        _glicose_urgente = (bool(re.search(r"dextrose|glicose|glucose", nome_n))
                            and _suspeita_hipoglicemia(texto_caso, suspeita))
        if not _glicose_urgente and _condicionado_a_confirmacao(texto_caso, nome_n):
            alertas.append(
                f"{nome}: não incluído porque o parecer só indica este tratamento após a confirmação diagnóstica, "
                "que ainda depende de exames. Inclua manualmente após a confirmação, se julgar adequado."
            )
            continue
        if ((any(o in nome_n for o in OPIOIDES_CLINICA) or _verdadeiro(bruto.get("controlado")))
                and _analgesico_condicional_sem_dor(texto_caso, nome_n)):
            alertas.append(
                f"{nome}: não incluído porque o parecer só o cita se houver dor, e os dados do paciente não descrevem dor. "
                "Inclua manualmente se avaliar dor no exame, se julgar adequado."
            )
            continue
        _pal = [w for w in nome_n.split() if w not in _SAIS_E_LIGACOES and len(w) >= 4]
        _base = (_pal[0] if _pal else "")[:7]
        if (caso_n and len(_base) >= 4 and (any(o in nome_n for o in OPIOIDES_CLINICA) or _verdadeiro(bruto.get("controlado")))
                and _base not in caso_n):
            alertas.append(
                f"{nome}: não incluído porque o parecer não indica este medicamento (cita apenas a classe ou a "
                "necessidade de analgesia). Escolha o fármaco e inclua manualmente, se julgar adequado."
            )
            continue
        if nome_n in vistos:
            continue
        vistos.add(nome_n)

        apresentacao = str(bruto.get("apresentacao") or "").strip()[:150]
        titulo = f"{nome} {apresentacao}".strip()

        conc_unidade = UNIDADES_CONCENTRACAO.get(_norm(bruto.get("concentracao_unidade")))
        conc_valor = bruto.get("concentracao_valor")
        if not (_numero(conc_valor) and conc_unidade):
            achada = _concentracao_da_apresentacao(apresentacao)
            if achada:
                conc_valor, conc_unidade = achada
        dose = _numero(bruto.get("dose_mg_kg"))
        posologia = str(bruto.get("posologia_texto") or "").strip()[:300]

        limite_dose = next((v for k, v in DOSE_MAXIMA_ESPECIFICA.items() if k in nome_n), DOSE_MAXIMA_MG_KG)
        if dose is not None and dose > limite_dose:
            alertas.append(f"{nome}: dose de {_fmt(dose)} mg/kg fora do plausível, item descartado.")
            continue
        bolus_glicose = False
        dosagem_bolus = None
        if dose is not None and dose >= 250 and any(k in nome_n for k in DOSE_MAXIMA_ESPECIFICA):
            bolus_glicose = True
            # bolus de glicose: a concentração decide o volume; 2,5% daria dezenas de mL e 50% puro é hiperosmolar
            conc_mgml = _numero(conc_valor) if conc_unidade == "mg/mL" else None
            if conc_mgml is None:
                pct = re.search(r"(\d+(?:[.,]\d+)?)\s*%", f"{nome} {apresentacao}")
                conc_mgml = float(pct.group(1).replace(",", ".")) * 10 if pct else None
            if conc_mgml is not None and conc_mgml < 100:
                vol = dose * peso / conc_mgml if peso else None
                alertas.append(
                    f"{nome}: a concentração de {_fmt(conc_mgml / 10)}% é inviável para bolus de {_fmt(dose)} mg/kg"
                    + (f" (≈ {_fmt(vol)} mL)" if vol else "")
                    + ". Item descartado: o usual é dextrose a 25% (dextrose 50% diluída 1:1), em bolus lento. "
                      "Inclua manualmente, se julgar adequado."
                )
                continue
            if conc_mgml is not None and conc_mgml > 250:
                # dextrose 50% não vai puro na veia periférica: o volume é recalculado para a diluição a 25% (1:1)
                alertas.append(
                    f"{nome}: a IA indicou dextrose acima de 25%, que é hiperosmolar. O volume foi recalculado para "
                    "dextrose a 25% (50% diluída 1:1); não administrar a 50% pura."
                )
            elif conc_mgml is None:
                alertas.append(f"{nome}: concentração não informada; para bolus usar dextrose a 25% (50% diluída 1:1).")
            conc_final = 250.0 if (conc_mgml is None or conc_mgml > 250) else conc_mgml
            if conc_final == 250.0:
                conc_valor, conc_unidade = 250, "mg/mL"
                titulo = "Dextrose a 25% (dextrose 50% diluída 1:1 com NaCl 0,9%), bolus intravenoso lento"
            # protocolo do VetAssist: bolus de 0,25 a 0,5 g/kg (1 a 2 mL/kg da solução a 25%), lento, com monitoração
            # da glicemia (risco de hiperglicemia de rebote)
            lo_mg, hi_mg = BOLUS_GLICOSE_MG_KG
            if peso:
                dosagem_bolus = (f"{_fmt(lo_mg)} a {_fmt(hi_mg)} mg/kg ({_fmt(lo_mg * peso)} a {_fmt(hi_mg * peso)} mg ≈ "
                                 f"{_fmt(lo_mg * peso / conc_final)} a {_fmt(hi_mg * peso / conc_final)} mL a {_fmt(conc_final / 10)}%)")
            else:
                dosagem_bolus = f"{_fmt(lo_mg)} a {_fmt(hi_mg)} mg/kg (calcular com o peso do paciente)"
            if not lo_mg <= dose <= hi_mg:
                alertas.append(
                    f"{nome}: dose do bolus padronizada na faixa de 0,25 a 0,5 g/kg (a IA sugeriu {_fmt(dose)} mg/kg). "
                    "Administrar lentamente e monitorar a glicemia (risco de hiperglicemia de rebote)."
                )
        faixa = next((f for k, f in FAIXAS_DOSE_REFERENCIA.items() if k in nome_n), None)
        if dose is not None and faixa and grupo in ("canino", "felino") and not faixa[0] <= dose <= faixa[1]:
            alertas.append(
                f"{nome}: dose de {_fmt(dose)} mg/kg fora da faixa de referência cadastrada "
                f"({_fmt(faixa[0])} a {_fmt(faixa[1])} mg/kg). Confira no formulário antes de emitir."
            )
        faixa_dia = next((f for k, f in FAIXAS_DOSE_DIARIA_REFERENCIA.items() if k in nome_n), None)
        freq_h = _numero(bruto.get("frequencia_horas"))
        if dose is not None and faixa_dia and freq_h and grupo == "canino":
            diaria = dose * 24 / freq_h
            if not faixa_dia[0] <= diaria <= faixa_dia[1]:
                alertas.append(
                    f"{nome}: a dose diária resultante é de {_fmt(diaria)} mg/kg/dia, fora da faixa de referência "
                    f"cadastrada ({_fmt(faixa_dia[0])} a {_fmt(faixa_dia[1])} mg/kg/dia). Confira dose e frequência no formulário."
                )
        if "lactulose" in nome_n:
            # Lactulose é xarope medido em mL/kg (não em mg/kg): a dose em mg/kg sugerida pela IA não se aplica.
            # Frequência única: a mesma usada no campo "Frequência" da receita (bruto), para o texto da dose não divergir.
            fh_lact = _numero(bruto.get("frequencia_horas")) or 8
            bruto["frequencia_horas"] = fh_lact
            freq_lact = _frequencia_texto(fh_lact).split(" (")[0].lower()   # ex.: "a cada 8 horas"
            if peso:
                dosagem = (f"0,5 a 1 mL/kg por via oral, {freq_lact}, ajustada pela resposta clínica. "
                           f"Com {_fmt(peso)} kg: {_fmt(0.5 * peso)} a {_fmt(peso)} mL por tomada.")
            else:
                dosagem = f"0,5 a 1 mL/kg por via oral, {freq_lact}, ajustada pela resposta clínica (calcular com o peso atual)."
            alertas.append(f"{nome}: dose em mL/kg (xarope). Confirme a faixa de referência e o ajuste com o veterinário.")
            dose = None
        elif dose is not None:
            dosagem = _calcular_dosagem(dose, peso, conc_valor,
                                        conc_unidade, alertas, nome)
        elif posologia:
            dosagem = posologia
        else:
            dosagem = "Definir a dose com o veterinário"
            alertas.append(f"{nome}: a IA não indicou dose segura. Defina a dose manualmente.")
        if dosagem_bolus:
            dosagem = dosagem_bolus

        tipo = _norm(bruto.get("disponibilidade")).upper().replace(" ", "_")
        if tipo not in TIPO_USO_ROTULO:
            tipo = "A_CONFIRMAR"

        dias_n = _numero(bruto.get("duracao_dias"))
        conc_n = _numero(conc_valor)
        # Líquido oral em cão/gato acima de 15 kg: comprimido costuma ser mais prático e padronizado.
        if (dose is not None and peso is not None and peso > 15 and conc_n and conc_unidade == "mg/mL"
                and _via_oral(via_bruta) and grupo in ("canino", "felino")):
            alertas.append(
                f"{nome}: líquido oral em animal de {_fmt(peso)} kg (≈ {_fmt(dose * peso / conc_n)} mL por tomada). "
                "Confirme que o produto existe e considere comprimido, mais prático nesse porte."
            )
        # Comprimido/cápsula que exigiria muitas unidades por tomada: provável apresentação inventada.
        if (dose is not None and peso is not None and conc_n and conc_unidade in ("mg/comprimido", "mg/cápsula")
                and grupo in ("canino", "felino")):
            n_un = dose * peso / conc_n
            if n_un > 4:
                alertas.append(
                    f"{nome}: com a apresentação de {_fmt(conc_n)} mg seriam ≈ {_fmt(n_un)} unidades por tomada. "
                    "Provável apresentação inexistente: confira a concentração comercial real antes de emitir."
                )
        # Concentração comercial usual (rede de segurança contra apresentação inventada).
        usual = next((u for k, u in CONCENTRACOES_USUAIS.items() if k in nome_n), None)
        if usual and conc_n and conc_unidade == "mg/mL" and not _via_oral(via_bruta) and conc_n not in usual:
            alertas.append(
                f"{nome}: a concentração injetável de {_fmt(conc_n)} mg/mL não é a usual no mercado "
                f"({', '.join(_fmt(u) for u in usual)} mg/mL). Confira o produto e recalcule o volume."
            )
        # Meloxicam em cães: 0,2 mg/kg só no 1º dia; manutenção 0,1 mg/kg/dia.
        if ("meloxicam" in nome_n and grupo == "canino" and dose is not None and dose > 0.1
                and dias_n and dias_n > 1):
            alertas.append(
                f"{nome}: 0,2 mg/kg é a dose do 1º dia; nos demais dias a manutenção usual em cães é 0,1 mg/kg. "
                "Como a receita repete a mesma dose por vários dias, ajuste dose ou duração."
            )
        if (dose is not None and peso is not None and conc_n and conc_unidade == "mg/mL"
                and grupo in ("canino", "felino")):
            volume = dose * peso / conc_n
            limite = LIMITE_VOLUME_ORAL_ML if _via_oral(via_bruta) else LIMITE_VOLUME_INJETAVEL_ML
            if volume > limite and "acetilcisteina" not in nome_n:   # NAC é diluída antes da aplicação
                alertas.append(
                    f"{nome}: volume de ≈ {_fmt(volume)} mL por tomada parece alto para esta espécie. Confira a "
                    "concentração do produto ou escolha outra apresentação (ex.: comprimido ou concentração maior)."
                )
        if (tipo == "CLINICA" and dias_n and freq_h and freq_h < 24
                and any(o in nome_n for o in OPIOIDES_CLINICA)):
            n_inicial = int(-(-dias_n * 24 // freq_h))
            if n_inicial > MAX_APLICACOES_OPIOIDE_CLINICA:
                dias_n = MAX_APLICACOES_OPIOIDE_CLINICA * freq_h / 24
                bruto["duracao_dias"] = dias_n
                alertas.append(
                    f"{nome}: limitado a {MAX_APLICACOES_OPIOIDE_CLINICA} aplicações na clínica (fase aguda); a IA "
                    f"havia sugerido {n_inicial}, o que exigiria {n_inicial} retornos do tutor. A continuação da "
                    "analgesia (ex.: analgésico oral para casa) fica a critério do veterinário. Ajuste manualmente, "
                    "se julgar necessário."
                )
        if tipo == "CLINICA" and dias_n and freq_h and freq_h < 24 and "acetilcisteina" not in nome_n:   # NAC é feita na internação
            n_aplic = int(-(-dias_n * 24 // freq_h))
            if n_aplic > 4:
                alertas.append(
                    f"{nome}: {n_aplic} aplicações na clínica equivalem a {n_aplic} retornos do tutor. Considere "
                    "1 ou 2 doses na fase aguda e analgesia oral no restante."
                )
        if tipo == "CLINICA" and dias_n and dias_n > MAX_DIAS_CLINICA:
            alertas.append(
                f"{nome}: aplicação na clínica por {int(round(dias_n))} dias. Confirme se haverá retornos diários "
                "ou prefira apresentação oral para uso em casa."
            )

        via = str(bruto.get("via") or "").strip().lower()[:40]
        obs = str(bruto.get("observacao") or "").strip()[:400]
        observacoes = " ".join(p for p in (f"Via: {via}." if via else "", obs) if p)

        recomendacoes = corrigir_siglas(str(bruto.get("recomendacoes") or "").strip()[:300])
        lista_controle = _lista_controle_valida(bruto.get("lista_controle"))
        lista_ref = next((l for k, l in LISTA_CONHECIDA.items() if k in nome_n), None)
        nota_lista = ""
        if lista_ref and lista_controle != lista_ref:
            if lista_controle:   # vai junto do aviso de controle especial (um aviso só por medicamento)
                nota_lista = f" A IA indicou a lista {lista_controle}; foi usada a {lista_ref}, confirme na norma vigente."
            lista_controle = lista_ref
        # A IA classifica; a lista fixa é só uma rede de segurança contra falso negativo.
        controlado = (_verdadeiro(bruto.get("controlado")) or bool(lista_controle)
                      or any(c in nome_n for c in POSSIVELMENTE_CONTROLADOS))
        if _isento_controle(nome_n):   # suplemento/probiótico/fluido não é controlado, mesmo que a IA tenha marcado
            controlado, lista_controle = False, None
        quantidade = None
        if controlado:
            lista_txt = f" (lista {lista_controle})" if lista_controle else ""
            if tipo == "CLINICA":   # aplicado na clínica: não há receituário para o tutor, só o controle interno
                alertas.append(
                    f"{nome}: medicamento de controle especial{lista_txt} (Portaria SVS/MS 344/98). "
                    f"Registre no controle de medicamentos controlados da clínica; não há receituário para o tutor.{nota_lista}"
                )
            else:
                alertas.append(
                    f"{nome}: medicamento de controle especial{lista_txt} (Portaria SVS/MS 344/98). "
                    "Confira a lista vigente, o tipo de receituário exigido (A1-A3: Notificação de Receita A; "
                    "B1-B2: Notificação de Receita B; C1: receita de controle especial) e a quantidade antes de emitir."
                    + nota_lista
                )
            if "manipulad" in _norm(apresentacao):
                alertas.append(
                    f"{nome}: apresentação manipulada de medicamento controlado. Confirme com a farmácia de "
                    "manipulação e use apenas o receituário correto."
                )
            quantidade = _quantidade_total(dose, peso, conc_valor, conc_unidade,
                                           bruto.get("frequencia_horas"), bruto.get("duracao_dias"),
                                           clinica=(tipo == "CLINICA"))
            if dias_n and dias_n > MAX_DIAS_CONTROLADO:
                alertas.append(
                    f"{nome}: medicamento controlado por {int(round(dias_n))} dias. Confirme a necessidade e "
                    "programe reavaliação."
                )

        if tipo == "CLINICA" and quantidade is None:
            # aplicação na clínica: o nº de aplicações e o volume total alimentam a cobrança na finalização
            quantidade = _quantidade_total(dose, peso, conc_valor, conc_unidade,
                                           bruto.get("frequencia_horas"), bruto.get("duracao_dias"), clinica=True)

        itens.append({
            "medicamento": titulo,
            "dosagem": dosagem,
            "frequencia": "Dose única" if bolus_glicose else _frequencia_texto(bruto.get("frequencia_horas")),
            "duracao": "repetir conforme a glicemia" if bolus_glicose else _duracao_texto(bruto.get("duracao_dias")),
            "tipo_uso": tipo,
            "tipo_uso_rotulo": TIPO_USO_ROTULO[tipo],
            "observacoes": observacoes,
            "controlado": controlado,
            "lista_controle": lista_controle,
            "recomendacoes": recomendacoes,
            "quantidade": quantidade,
        })
        meta.append((nome_n, sistemica))

    if (grupo == "canino" and any(m in _norm(suspeita) for m in MARCADORES_REPRODUCAO)
            and any(any(a in _norm(it["medicamento"]) for a in ANTIMICROBIANOS) for it in itens)):
        alertas.append(
            "Quadro reprodutivo em cão: colha sêmen, secreção e sangue (cultura, PCR e sorologia para Brucella canis) "
            "ANTES da primeira dose do antimicrobiano, para não comprometer o isolamento do agente."
        )
    antimicrobianos = [it["medicamento"] for it in itens
                       if any(a in _norm(it["medicamento"]) for a in ANTIMICROBIANOS)]
    if len(antimicrobianos) > 1:
        alertas.append(
            "Mais de um antimicrobiano na receita (" + "; ".join(antimicrobianos) + "). Confirme se a associação "
            "é intencional; em geral inicia-se com um só e ajusta-se pelo antibiograma."
        )

    # AINE + corticosteroide na mesma receita: risco de úlcera. Remove os dois e deixa a escolha ao veterinário.
    idx_aine = {i for i, (n, s) in enumerate(meta) if s and any(a in n for a in AINES)}
    idx_cort = {i for i, (n, s) in enumerate(meta) if s and any(c in n for c in CORTICOIDES)}
    if idx_aine and idx_cort:
        remover = idx_aine | idx_cort
        nomes = ", ".join(itens[i]["medicamento"].split(" ")[0] for i in sorted(remover))
        itens = [it for i, it in enumerate(itens) if i not in remover]
        alertas.append(
            f"AINE e corticosteroide não podem ser prescritos juntos (risco de úlcera gastrointestinal). "
            f"Itens removidos: {nomes}. Escolha um deles e inclua manualmente."
        )

    # Antieméticos alternativos ("maropitant OU ondansetrona" no parecer) não viram dois itens: mantém o primeiro.
    _ANTIEMETICOS = ("maropitant", "ondansetron", "metoclopramida", "metoclopramid")
    idx_antiem = [i for i, it in enumerate(itens) if any(a in _norm(it["medicamento"]) for a in _ANTIEMETICOS)]
    if len(idx_antiem) > 1:
        mantido = itens[idx_antiem[0]]["medicamento"].split(" ")[0]
        removidos = ", ".join(itens[i]["medicamento"].split(" ")[0] for i in idx_antiem[1:])
        itens = [it for i, it in enumerate(itens) if i not in set(idx_antiem[1:])]
        alertas.append(
            f"Antiemético: a IA sugeriu mais de um ({mantido} e {removidos}), em geral como alternativas. "
            f"Mantido apenas {mantido}; inclua {removidos} manualmente se julgar adequado."
        )

    # NAC na intoxicação por paracetamol: ataque e manutenção ficam claros para quem aplica
    for it in itens:
        if it["medicamento"].startswith("Acetilcisteína (dose de ataque)"):
            it["frequencia"], it["duracao"] = "Dose única (ataque)", "Seguir com a manutenção"
        elif it["medicamento"].startswith("Acetilcisteína (manutenção)"):
            it["frequencia"], it["duracao"] = "A cada 6 horas", "7 aplicações (≈ 42 h), após o ataque"
        else:
            continue
        it["recomendacoes"] = ("Diluir em NaCl 0,9% (solução a no máximo 5%) e aplicar por via intravenosa lenta, em 15 a 20 minutos, "
                               "de preferência com filtro. Monitorar metemoglobinemia (mucosas), hemograma com corpúsculos de Heinz "
                               "e função hepática.")
    for aviso in dados.get("alertas") or []:
        if isinstance(aviso, str) and aviso.strip():
            n_av = _norm(aviso)
            # Cães e gatos: sem alerta genérico de notificação (só a barragem trata raiva etc.).
            if (grupo in ("canino", "felino") and "notific" in n_av and "raiva" not in n_av
                    and any(k in n_av for k in ("obrigatori", "oficial", "mapa", "imediat"))):
                continue
            alertas.append(corrigir_siglas(_cortar_texto(aviso.strip(), 300)))
    itens, alertas_antidoto = _antidoto_paracetamol(grupo, peso, texto_caso, suspeita, itens)
    if alertas_antidoto:
        alertas = alertas_antidoto + alertas
    novos_dermato, alertas_dermato = _plano_dermato_canino(grupo, peso, texto_caso, suspeita, itens)
    if novos_dermato or alertas_dermato:
        itens = itens + novos_dermato
        # o aviso genérico "tratamento será definido após os exames" contradiz o plano inicial
        alertas = [a for a in alertas if "sera definido" not in _norm(a)]
        alertas = alertas_dermato + alertas
    # Aplicação feita na clínica não é prescrição para o tutor: sai da receita e vira registro/aviso.
    clinicos = [it for it in itens if it.get("tipo_uso") == "CLINICA"]
    if clinicos:
        itens = [it for it in itens if it.get("tipo_uso") != "CLINICA"]
        # As aplicações não entram nos alertas: aparecem no quadro próprio da receita (campo aplicacoes_clinica).
    return {"itens": itens, "alertas": alertas[:15], "aplicacoes_clinica": clinicos}


def _doenca_oficial_do_caso(d: dict, db: Session) -> Optional[dict]:
    """Barragem sanitária: a doença oficial do caso (ou None). Usada pelas rotas que NÃO
    podem consultar o LLM quando há doença de notificação/controle oficial."""
    return doenca_do_parecer(d.get("parecer_copiloto"), d.get("especie"), db=db) or \
        detectar_doenca_oficial(d.get("suspeita_diagnostica") or "", d.get("especie"), db=db)


def _alertas_receita_oficial(doenca: dict) -> List[str]:
    alertas = [
        f"Suspeita de doença de notificação obrigatória: {doenca['nome']}.",
        doenca.get("tratamento") or "Não há tratamento medicamentoso autorizado para esta condição: não prescrever fármacos "
        "(antimicrobianos, AINEs, corticosteroides ou medicamentos humanos).",
        "Isolar imediatamente os animais suspeitos e restringir o trânsito até a orientação oficial.",
        f"Notificar imediatamente: {doenca.get('orgao') or 'serviço veterinário oficial (MAPA / órgão estadual de defesa sanitária)'}.",
        "A destinação dos animais (ex.: sacrifício sanitário) é definida e conduzida exclusivamente "
        "pelo serviço oficial após a confirmação laboratorial.",
    ]
    if doenca.get("aviso"):
        alertas.append(doenca["aviso"])
    return alertas


def _resposta_barragem_receita(doenca: dict, peso: Optional[float]) -> dict:
    return {
        "itens": [],
        "alertas": _alertas_receita_oficial(doenca),
        "peso_usado": peso,
        "provedor": "barragem_sanitaria",
        "modelo": None,
        "doenca_oficial": doenca["nome"],
        "aviso": f"Suspeita de {doenca['nome']}: doença de notificação oficial. Nenhum medicamento "
                 "é sugerido; o veterinário pode adicionar itens manualmente, sob sua responsabilidade.",
    }



# Acentos que a IA costuma omitir em textos clínicos. Só palavras que quase nunca têm outro sentido em português.
_ACENTOS_CLINICOS = {
    "liquido": "líquido", "liquidos": "líquidos", "cardiaco": "cardíaco", "cardiacos": "cardíacos",
    "cardiaca": "cardíaca", "cardiacas": "cardíacas", "continuo": "contínuo", "continuos": "contínuos",
    "pressao": "pressão", "hipoperfusao": "hipoperfusão", "hemoperitonio": "hemoperitônio",
    "funcao": "função", "fisiologico": "fisiológico", "tambem": "também", "nao": "não",
}
_RE_ACENTOS = re.compile(r"\b(" + "|".join(sorted(map(re.escape, _ACENTOS_CLINICOS), key=len, reverse=True)) + r")\b",
                         re.IGNORECASE)


def _corrigir_acentos(valor):
    """Aplica as correções de acento em todos os textos de uma estrutura (dict, lista ou string)."""
    if isinstance(valor, str):
        def trocar(m):
            certo = _ACENTOS_CLINICOS[m.group(0).lower()]
            if m.group(0).isupper():
                return certo.upper()
            if m.group(0)[0].isupper():
                return certo[0].upper() + certo[1:]
            return certo
        return _RE_ACENTOS.sub(trocar, valor)
    if isinstance(valor, list):
        return [_corrigir_acentos(x) for x in valor]
    if isinstance(valor, dict):
        return {k: _corrigir_acentos(x) for k, x in valor.items()}
    return valor


@router.post("/sugerir-receita")
def sugerir_receita(
    ctx: ContextoClinico,
    usuario_logado=Depends(exigir_perfil(PERFIS_CLINICOS)),
    db: Session = Depends(get_db),
):
    d = _carregar_contexto(db, ctx)
    _exigir_parecer(d)

    # Barragem sanitária: doença oficial NÃO passa pelo LLM. Receita vazia + alerta fixo.
    doenca = _doenca_oficial_do_caso(d, db)
    if doenca:
        logger.info("sugerir-receita: barragem aplicada (%s), LLM não consultado", doenca["nome"])
        return _resposta_barragem_receita(doenca, d.get("peso"))

    prompt = (
        "Você é um médico veterinário clínico experiente no Brasil, apoiando a elaboração de uma "
        "receita. Com base SOMENTE no caso abaixo, sugira o tratamento medicamentoso necessário.\n\n"
        f"CASO:\n{_texto_do_caso(d)}\n\n"
        "REGRAS OBRIGATÓRIAS:\n"
        "1. Sugira os medicamentos justificados pelo parecer clínico para um suporte terapêutico completo e seguro, sem omitir itens essenciais (ex: analgésicos), SALVO nas exceções de segurança (2.3 e regra 7), que PREVALECEM sobre esta regra. Se nenhum medicamento for justificado, devolva a lista vazia (mas veja a regra 1.1: sintoma tratável não é \"nenhum medicamento justificado\"). Protetor gástrico só se o parecer descrever AINE, corticoide, vômito, gastrite ou risco gastrointestinal.\n"
        "1.1 SUPORTE SINTOMÁTICO OBRIGATÓRIO (CHECKLIST): enquanto o diagnóstico definitivo depende de exames, NÃO devolva a lista vazia nem apenas a fluidoterapia. Para CADA sintoma do caso, a receita deve conter ao menos um item de suporte seguro para a espécie, idade e peso, a menos que haja contraindicação clara (explique em \"alertas\"): (a) DIARREIA → (i) fluidoterapia (ex.: Ringer com lactato, disponibilidade CLINICA) se houver desidratação OU risco de desidratação; E (ii) item ORAL PARA CASA de suporte intestinal: probiótico/simbiótico veterinário (ex.: Enterococcus faecium, pasta ou sachê; disponibilidade VETERINARIO) e/ou protetor de mucosa intestinal (ex.: esmectita/diosmectita), com posologia_texto quando não houver dose em mg/kg; (b) FEBRE (temperatura acima do limite da espécie; em gatos e cães, ≥ 39,5 °C) → um antitérmico seguro para a espécie, de preferência aplicado na clínica (disponibilidade CLINICA), em dose única ou curta, com dose conservadora para filhotes (ex.: dipirona sódica); NÃO use AINE enquanto o paciente estiver desidratado (regra 7) e NUNCA paracetamol/ibuprofeno; (c) VÔMITO/NÁUSEA → (i) antiemético seguro para a espécie (ex.: maropitant; injetável na clínica quando o vômito é intenso); E (ii) itens ORAIS PARA CASA de suporte: protetor gástrico (ex.: omeprazol; sucralfato só se justificado) e probiótico/simbiótico veterinário, com a recomendação de iniciar a via oral quando os vômitos cessarem e o animal aceitar água; se o caso mostrar vômito persistente com recusa total de água ou prostração, inclua em \"alertas\" que a via oral pode não ser retida e que o veterinário deve avaliar observação/internação com fluidoterapia; (d) DOR → analgésico proporcional à gravidade (regra 7). Antimicrobianos e antiparasitários só quando a suspeita clínica os justificar, com alerta para confirmar nos exames; o fato de o tratamento específico depender dos exames NÃO dispensa o suporte acima. Em diarreia com suspeita infecciosa (ex.: panleucopenia/parvovirose), NÃO prescreva inibidores de motilidade (loperamida, difenoxilato, butilescopolamina isolada) e informe isso em \"alertas\". Lista vazia só é aceitável quando não há nenhum sintoma a tratar ou quando valem as exceções 2.3 e 7.\n"
        "1.2 QUADRO OCULAR (secreção, olho vermelho, dor ocular, blefaroespasmo): enquanto a úlcera de córnea não foi descartada pela fluoresceína, NÃO prescreva corticoide (tópico ou sistêmico) nem anestésico tópico, e não sugira colírio, pomada ou lubrificante que possa alterar o teste lacrimal de Schirmer antes de ele ser feito; a conduta específica (lubrificante, imunomodulador, antibiótico etc.) só entra depois dos testes oftálmicos, e a limpeza periocular com solução salina estéril é a única medida imediata. Se o parecer já informar o resultado dos testes (Schirmer e fluoresceína), siga o parecer. Nesse cenário de espera, é válido devolver a lista de medicamentos vazia, registrando o motivo em \"alertas\".\n"
        "2. ESPÉCIE E TOXICOLOGIA VETERINÁRIA: Doses, segurança e antídotos dependem OBRIGATORIAMENTE da ESPÉCIE. "
        "É expressamente proibido sugerir tratamentos humanos tóxicos para animais (ex.: paracetamol/permetrina/azul de metileno para felinos; ibuprofeno/diclofenaco para cães). Para intoxicação por Paracetamol, o antídoto padrão é a Acetilcisteína.\n"
        "2.1 TOXICOLOGIA DE LAGOMORFOS E ROEDORES: É TERMINANTEMENTE PROIBIDO prescrever penicilinas (ex: Amoxicilina), lincosamidas ou cefalosporinas por via ORAL para coelhos, porquinhos-da-índia e chinchilas. Estas substâncias causam enterotoxemia e morte nestas espécies. Se uma destas drogas tiver sido prescrita acidentalmente ou administrada pelo tutor, OBRIGATORIAMENTE gere um alerta sobre a necessidade de estabilização do choque e disbiose cecal.\n"
        "2.2 ANIMAIS DE PRODUÇÃO E AQUICULTURA: Para espécies de produção (corte/consumo humano), é OBRIGATORIAMENTE NECESSÁRIO informar no campo de "
        "alertas ou recomendações o período de carência (retirada) regulamentado pelos órgãos competentes para o fármaco prescrito, garantindo a segurança alimentar.\n"
        "2.3 DOENÇA DE NOTIFICAÇÃO OFICIAL: Se o caso sugerir doença de notificação obrigatória ou de controle oficial (ex.: raiva, febre aftosa, mormo, influenza aviária, Newcastle, peste suína; em cães e gatos, só doenças de notificação oficial para essas espécies, como a raiva), NÃO prescreva nenhum medicamento: devolva \"medicamentos\": [] e, em \"alertas\", apenas a orientação de isolar o animal e notificar o serviço veterinário oficial. Em cães e gatos NÃO escreva alerta de notificação obrigatória, exceto para raiva.\n"
        "3. NÃO invente dose. Para espécie exótica/silvestre sem dose bem estabelecida na "
        "literatura, deixe dose_mg_kg como null e escreva em posologia_texto "
        "\"definir dose com o veterinário\".\n"
        "4. Informe a dose em mg/kg POR TOMADA (dose_mg_kg) e a concentração do produto "
        "comercial (concentracao_valor + concentracao_unidade). NÃO calcule mg totais, mL nem frações: o sistema Python fará essa matemática. Para uso "
        "tópico, oftálmico ou sem dose em mg/kg, deixe dose_mg_kg null e descreva em posologia_texto.\n"
        "5. frequencia_horas é o intervalo em horas (24, 12, 8, 6...). duracao_dias é um número.\n"
        "6. disponibilidade: \"HUMANO\" (comum em farmácia/drogaria), \"VETERINARIO\" (vendido em "
        "pet shop, agropecuária ou clínica veterinária) ou \"CLINICA\" (injetável aplicado na clínica).\n"
        "7. PROPORCIONALIDADE E INTERAÇÕES FATAIS: A prescrição deve ser compatível com a gravidade. Evite opioides fortes em quadros leves; quando indicados, pelo menor tempo necessário (poucos dias, com reavaliação). "
        "É EXPRESSAMENTE PROIBIDO prescrever AINEs e Corticosteroides simultaneamente (risco severo de úlcera). NUNCA prescreva AINEs para pacientes com suspeita de intoxicação aguda, desidratação severa ou falência renal/hepática.\n"
        "8. MEDICINA BASEADA EM EVIDÊNCIAS: Mantenha o foco estritamente na medicina alopática veterinária. É proibido prescrever ou sugerir chás, simpatias, homeopatia não comprovada ou remédios caseiros humanos.\n"
        "9. controlado: SUPLEMENTOS, probióticos, prebióticos, vitaminas, argilas (esmectita), protetores de mucosa e fluidos NÃO são controlados (false e null). Marque true se o princípio ativo consta nas listas de controle especial da Portaria "
        "SVS/MS 344/98 da ANVISA (listas A1 a C5) OU nas normativas de controle especial do MAPA "
        "(ex: IN 35/2017 para anestésicos). Nesse caso informe a lista em lista_controle (ex: 'C1', 'MAPA'). Caso contrário, false e null.\n"
        "9.1 observacao: descreva só a finalidade do medicamento (ex.: \"Analgesia\"). É proibido classificar antimicrobiano como \"de primeira linha\", \"de escolha\" ou semelhante, e afirmar espectro ou eficácia (ex.: \"útil contra E. coli\"); diga apenas a via e a finalidade (ex.: \"Antimicrobiano\").\n"
        "10. recomendacoes: orientações práticas de administração para ESTE paciente. Máximo de 250 caracteres, em português.\n"
        "11. PROIBIDO INVENTAR CONCENTRAÇÕES E DOSES (MATEMÁTICA PREGUIÇOSA): É terminantemente proibido criar apresentações fictícias (ex: \"1 mg/comprimido\" para Maropitant) apenas para contornar a matemática. Use EXATAMENTE os miligramas reais de prateleira da indústria (ex: 16 mg, 20 mg). O sistema Python fará o cálculo do fracionamento. Se incompatível com o peso, prescreva como Fórmula Manipulada, EXCETO medicamento de controle especial: nele use a apresentação comercial real ou deixe a dose para o veterinário. Se for uma ESPÉCIE EXÓTICA e a dose da medicação escolhida (ex: Enrofloxacino, Metoclopramida, Meloxicam) precisar ser confirmada, escreva na via 'A definir' e deixe a dose_mg_kg como null. Não adivinhe a quantidade em ml.\n"
        "11.1 Escreva a apresentação em português (\"comprimido\", nunca \"tablet\"). Buprenorfina injetável existe a 0,3 mg/mL.\n"
        "12. É EXPRESSAMENTE PROIBIDO INVENTAR CONCENTRAÇÕES DE PRATELEIRA: Use as concentrações reais da indústria brasileira aprovadas pelos órgãos competentes. Se a IA decidir transformar um medicamento que só existe em comprimido (como Maropitant ou Famotidina) numa suspensão oral ou xarope, deve OBRIGATORIAMENTE escrever 'Fórmula Manipulada' no nome da apresentação.\n"
        "13.1 SEM INDICAÇÃO DE MEDICAMENTO: se o parecer disser que não há indicação de terapia medicamentosa no momento, a receita deve ficar vazia ou conter só itens de suporte que o próprio parecer recomendar; NÃO prescreva medicamento de tratamento específico (ex.: lactulose, antibiótico, antiemético) que o parecer não tenha indicado.\n"
        "13. PRIORIDADE PARA VIA ORAL: Como o tratamento é domiciliar, priorize SEMPRE apresentações para uso oral (comprimidos, cápsulas, gotas, suspensão). NÃO prescreva formulações injetáveis para uso em casa. Se for injetável, que seja estritamente para disponibilidade \"CLINICA\". EXCEÇÃO: fármaco sem eficácia por via oral na espécie (ex.: buprenorfina em cães) deve ser indicado como injetável (SC/IM/IV) para aplicação na clínica, com disponibilidade \"CLINICA\". Aplicação na clínica NÃO serve para uso domiciliar contínuo: limite-a à fase aguda (poucos dias) e use via oral no restante. Em cães e gatos acima de 15 kg prefira comprimidos; líquidos só para animais pequenos ou doses que não caibam em comprimido, com volume plausível por tomada (oral até cerca de 10 mL; injetável até cerca de 5 mL por local).\n"
        "13.1 BRUCELOSE CANINA: se a SUSPEITA for brucelose canina, NÃO prescreva antimicrobiano (a colheita de exames vem antes e o protocolo é definido após a confirmação). Prescreva apenas o sintomático indicado no parecer.\n"
        "14. ALERTAS DE SEGURANÇA (MEDICINA DEFENSIVA): Seja cauteloso com a alta. Inclua no array 'alertas' ou nas 'recomendacoes' instruções rigorosas para o tutor: proibir a automedicação e orientar retorno imediato à clínica em caso de piora; \"monitorar sinais de hipersensibilidade\" só entra se houver medicamento prescrito (sem medicamento, não mencione hipersensibilidade). Se indicar antibióticos, respeite a janela terapêutica mínima (nunca 2 ou 3 dias). Indique UM antimicrobiano por vez: antibiótico de segunda linha citado no parecer \"se houver piora\" NÃO entra na receita inicial.\n"
        "14.1 ALERTAS FIÉIS AO PARECER: os alertas não podem ir além do parecer. Não escreva \"imediato\", \"agudo\", \"urgente\" ou \"urgência\" se o parecer não usou o termo (ex.: parecer que \"recomenda internamento\" não vira \"internamento imediato\"; quadro sem anotação de início agudo não vira \"dor aguda\"). Os alertas são lidos pelo veterinário que já está atendendo: não mande \"procurar atendimento veterinário\". Se o parecer recomenda internamento ou adia o tratamento para depois dos exames, o alerta diz apenas isso (ex.: \"Internamento recomendado no parecer; prescrição definida após os exames\").\n"
        "14.2 TOM DOS ALERTAS: escreva os alertas de segurança como orientação direta ao tutor, nunca como ordem ao veterinário (errado: \"Proibir a automedicação e orientar retorno\"; certo: \"Não medicar o animal sem orientação veterinária; retornar à clínica se houver piora\"). Não use \"imediato\" nesse alerta.\n"
        "14.3 PACIENTE INSTÁVEL SEM RECEITA: se o parecer descreve emergência ou instabilidade (ex.: dispneia, cianose, choque) e nenhum medicamento vai para a receita, inclua em 'alertas' que o tratamento é feito na clínica e que não há prescrição ambulatorial; a prescrição hospitalar fica a critério do veterinário.\n"
        "14.4 ALERTAS CURTOS: cada alerta com no máximo 200 caracteres e uma única ideia; divida em mais de um alerta em vez de escrever um texto longo.\n"
        "15. SILÊNCIO ESTRUTURAL (PROIBIDO META-COMENTÁRIOS): É expressamente proibido justificar suas escolhas, narrar suas ações ou conversar com o sistema dentro dos valores do JSON. Não escreva justificativas como 'O fracionamento será realizado pelo sistema', 'A IA decidiu' ou 'Conforme a regra'. Os campos de texto devem conter APENAS orientações clínicas diretas e pragmáticas para o tutor, redigidas no jargão veterinário brasileiro (nunca traduza literalmente do inglês, ex: use 'claudicação' e não 'lamença').\n"
        "16.2 FÁRMACO NÃO NOMEADO: se o parecer cita apenas a classe (ex.: \"analgesia com opioides\", \"caso seja indicada analgesia\") ou condiciona o uso (\"caso seja indicada\"), NÃO escolha o fármaco por conta própria: devolva sem esse medicamento e registre em 'alertas' que o parecer não nomeia o fármaco.\n"
        "16.1 MEDICAMENTO CONDICIONADO A EXAME: se o parecer condicionar um medicamento ao resultado de exame (ex.: AINE \"após a confirmação das funções renal e hepática\"), NÃO o inclua na receita; registre em 'alertas' que ele depende do resultado. O mesmo vale quando o parecer só indica o tratamento APÓS a confirmação do diagnóstico (ex.: \"Conduta terapêutica (se confirmado): iniciar X\"): nesse caso a receita fica SEM esse medicamento e o alerta diz que o tratamento será definido após a confirmação.\n"
        "16. FIDELIDADE AO PARECER: a receita executa o parecer clínico, não o reescreve. Use SOMENTE fármacos citados no parecer, com a mesma dose (mg/kg) e a mesma frequência. Mantenha a via do parecer; só altere a via quando a regra 7, 13 ou 2.1 exigir (injetável para uso domiciliar vira disponibilidade \"CLINICA\"; fármaco ineficaz por via oral na espécie continua injetável) e, nesse caso, mantenha o MESMO fármaco. Todo analgésico ou anti-inflamatório citado no parecer deve constar na receita; se algum for omitido por segurança (regra 7), registre o motivo em 'alertas'. Se o parecer citar via ou dose incoerente para a espécie, escolha a via correta e descreva o ajuste em 'alertas' em uma frase clínica.\n"
        "17. Não escreva nada fora do JSON.\n\n"
        "FORMATO (JSON):\n"
        "{\"medicamentos\": [{\"nome\": \"Dipirona sódica\", \"apresentacao\": \"gotas 500 mg/mL\", "
        "\"concentracao_valor\": 500, \"concentracao_unidade\": \"mg/mL\", \"dose_mg_kg\": 25, "
        "\"posologia_texto\": null, \"via\": \"oral\", \"frequencia_horas\": 8, \"duracao_dias\": 5, "
        "\"disponibilidade\": \"HUMANO\", \"controlado\": false, \"lista_controle\": null, \"recomendacoes\": \"Administrar junto com o alimento.\", \"observacao\": \"Indicado para analgesia.\"}], "
        "\"alertas\": [\"cuidados gerais, interações ou monitoramento\"]}"
    )
    try:
        resp = gerar_json(db, prompt, validar=_validar_estrutura_receita, timeout=TIMEOUT_ATENDIMENTO_SEGUNDOS)
    except IAIndisponivelError as exc:
        _erro_ia(exc)

    # Shunt/encefalopatia hepática: a lactulose é a base da conduta. Se a IA não a trouxe (ela nem sempre cita
    # no parecer), é incluída aqui, com a dose em mL/kg, para o veterinário conferir.
    if _suspeita_shunt(d) and isinstance(resp.dados, dict):
        meds_ia = resp.dados.get("medicamentos")
        if not isinstance(meds_ia, list):
            meds_ia = []
            resp.dados["medicamentos"] = meds_ia
        if not any("lactulos" in _norm(str(m.get("nome") or "")) for m in meds_ia if isinstance(m, dict)):
            meds_ia.append({"nome": "Lactulose", "apresentacao": "xarope 667 mg/mL",
                            "concentracao_valor": 667, "concentracao_unidade": "mg/mL", "via": "oral",
                            "dose_mg_kg": None, "frequencia_horas": 8, "duracao_dias": 30,
                            "disponibilidade": "HUMANO", "posologia_texto": "",
                            "observacao": "Redução da absorção de amônia e acidificação do meio colônico.",
                            "recomendacoes": "", "lista_controle": None, "controlado": False})
    receita = _montar_receita(
        resp.dados, d.get("peso"), d["grupo"],
        sensivel_oral=_roedor_ou_lagomorfo(d.get("especie"), d.get("sub_especie"), d.get("raca"),
                                           d.get("nome_cientifico")),
        texto_caso=_texto_do_caso(d),
        suspeita=d.get("suspeita_diagnostica") or "",
    )
    receita = _corrigir_acentos(receita)

    # Segunda barragem, agora sobre a SAÍDA do LLM: se ele mesmo apontou doença oficial que a
    # detecção do parecer não pegou, a receita é descartada e vale o alerta fixo.
    texto_saida = " ".join(
        [str(i.get(k) or "") for i in receita["itens"] for k in ("medicamento", "observacoes", "recomendacoes")]
        + [a for a in (resp.dados.get("alertas") or []) if isinstance(a, str)]
    ).strip()
    doenca_saida = detectar_doenca_oficial(texto_saida, d.get("especie"), db=db) if texto_saida else None
    if doenca_saida:
        logger.warning("sugerir-receita: barragem aplicada na SAÍDA do LLM (%s)", doenca_saida["nome"])
        return _resposta_barragem_receita(doenca_saida, d.get("peso"))

    fixos = _alertas_esporotricose(d)
    if fixos:
        # troca os avisos genéricos da IA sobre luvas/isolamento pelos fixos, sem duplicar
        receita["alertas"] = [a for a in receita["alertas"]
                              if not re.search(r"(?i)luvas|isol|avalia[çc][ãa]o m[ée]dica humana|atendimento m[ée]dico|itraconazol|notifica", a)]
        receita["alertas"] = (fixos + receita["alertas"])[:15]
    if _suspeita_shunt(d):
        receita["alertas"] = [a for a in receita["alertas"]
                              if not re.search(r"(?i)(lipidose|fluidoterapia|ringer|diazepam|benzodiazep)", a)]
        receita["alertas"] = (_ALERTAS_SHUNT + receita["alertas"])[:15]
    if _suspeita_lipidose(d):
        # a IA costuma escrever que a nutrição "será definida após a confirmação diagnóstica": troca pelo aviso fixo
        receita["alertas"] = [a for a in receita["alertas"]
                              if not re.search(r"(?i)(suporte\s+nutricional|sonda|fluidoterapia|ringer)", a)]
        receita["alertas"] = (_ALERTAS_LIPIDOSE + receita["alertas"])[:15]
    if d.get("peso") is None:
        receita["alertas"].insert(0, "Peso não informado: as doses não foram calculadas.")
    receita.update({
        "peso_usado": d.get("peso"),
        "provedor": resp.provedor,
        "modelo": resp.modelo,
        "aviso": "Sugestão gerada por IA. Doses, apresentações e disponibilidade precisam ser "
                 "conferidas pelo veterinário responsável antes da emissão.",
    })
    return receita


def _validar_analise(dados: dict) -> dict:
    if not isinstance(dados.get("medicamentos"), list):
        raise ValueError("JSON sem a lista 'medicamentos'.")
    return dados


@router.post("/analisar-medicamentos")
def analisar_medicamentos(
    corpo: AnaliseMedicamentos,
    usuario_logado=Depends(exigir_perfil(PERFIS_CLINICOS)),
    db: Session = Depends(get_db),
):
    """
    Para medicamentos incluídos/editados à mão: a IA classifica o controle especial e escreve
    as recomendações de administração considerando o paciente e os demais itens da receita.
    """
    d = _carregar_contexto(db, corpo)

    # Barragem sanitária: em doença oficial não há análise de receita pelo LLM. Quem adicionou o
    # medicamento à mão recebe o alerta fixo; o controle especial segue só a lista fixa (sem LLM).
    doenca = _doenca_oficial_do_caso(d, db)
    if doenca:
        logger.info("analisar-medicamentos: barragem aplicada (%s), LLM não consultado", doenca["nome"])
        alerta = (f"Prescrição não recomendada: suspeita de {doenca['nome']}, doença de notificação "
                  "oficial sem tratamento medicamentoso autorizado. Notifique o serviço veterinário oficial.")
        saida = []
        for m in corpo.medicamentos:
            nome_n = _norm(m.medicamento)
            saida.append({
                "medicamento": m.medicamento,
                "controlado": any(c in nome_n for c in POSSIVELMENTE_CONTROLADOS),
                "lista_controle": None,
                "recomendacoes": alerta,
            })
        return {
            "itens": saida,
            "alertas": _alertas_receita_oficial(doenca),
            "provedor": "barragem_sanitaria",
            "modelo": None,
            "doenca_oficial": doenca["nome"],
        }

    linhas = "\n".join(
        f"{i + 1}. {m.medicamento}"
        f" | dosagem: {m.dosagem or '-'} | frequência: {m.frequencia or '-'} | duração: {m.duracao or '-'}"
        for i, m in enumerate(corpo.medicamentos)
    )
    prompt = (
        "Você é um médico veterinário clínico experiente no Brasil, revisando uma receita.\n\n"
        f"PACIENTE E CASO:\n{_texto_do_caso(d)}\n\n"
        f"MEDICAMENTOS DA RECEITA:\n{linhas}\n\n"
        "REGRAS OBRIGATÓRIAS PARA CADA MEDICAMENTO (na MESMA ORDEM):\n"
        "1. controlado: true se o princípio ativo consta nas listas de controle especial da Portaria "
        "SVS/MS 344/98 da ANVISA (listas A1 a C5) OU nas normativas de controle especial do MAPA "
        "(ex: IN 35/2017 para anestésicos veterinários). Nesse caso, informe a lista correspondente "
        "em lista_controle (ex: 'C1', 'MAPA'); caso contrário, false e null.\n"
        "2. recomendacoes: orientações práticas de administração para ESTE paciente (espécie, peso e idade): "
        "relação com alimentação ou jejum, horário, intervalo em relação aos OUTROS medicamentos desta "
        "receita, interações e sinais para suspender e procurar a clínica.\n"
        "3. SILÊNCIO ESTRUTURAL E MEDICINA VETERINÁRIA: Escreva APENAS a orientação clínica direta e imperativa "
        "para o tutor ler na receita impressa (ex: 'Dar de estômago vazio', 'Suspender em caso de vômito'). "
        "PROIBIDO meta-comentários. Baseie-se estritamente na farmacologia veterinária da ESPÉCIE do paciente. "
        "Máximo de 250 caracteres, em português, sem repetir dose nem frequência. Se não houver nada relevante, use null.\n"
        "4. ALERTA DE INTERAÇÕES GRAVES: Se o veterinário prescreveu AINEs e Corticosteroides na mesma receita, "
        "ou se prescreveu medicamentos humanos perigosos para a espécie (ex: paracetamol para gatos), USE o campo "
        "'recomendacoes' para alertar o tutor a confirmar a prescrição com a clínica imediatamente, devido ao alto risco.\n"
        "5. MEDICINA BASEADA EM EVIDÊNCIAS: Se o usuário inseriu terapias não convencionais (chás, homeopatia), "
        "apenas deixe a recomendacao como null. Não endosse nem crie posologias para tratamentos sem base científica.\n"
        "6. Não escreva nada fora do JSON.\n\n"
        "FORMATO (JSON):\n"
        "{\"medicamentos\": [{\"nome\": \"Sucralfato\", \"controlado\": false, \"lista_controle\": null, "
        "\"recomendacoes\": \"Dar de estômago vazio. Manter intervalo de pelo menos 2 horas em relação aos outros medicamentos.\"}]}"
    )
    try:
        resp = gerar_json(db, prompt, validar=_validar_analise, timeout=TIMEOUT_ATENDIMENTO_SEGUNDOS)
    except IAIndisponivelError as exc:
        _erro_ia(exc)

    brutos = [b for b in resp.dados["medicamentos"] if isinstance(b, dict)]
    por_nome = {_norm(b.get("nome")): b for b in brutos if b.get("nome")}
    saida = []
    for i, m in enumerate(corpo.medicamentos):
        bruto = brutos[i] if len(brutos) == len(corpo.medicamentos) else por_nome.get(_norm(m.medicamento), {})
        lista = _lista_controle_valida(bruto.get("lista_controle"))
        nome_n = _norm(m.medicamento)
        saida.append({
            "medicamento": m.medicamento,
            "controlado": (not _isento_controle(nome_n)
                           and (_verdadeiro(bruto.get("controlado")) or bool(lista)
                                or any(c in nome_n for c in POSSIVELMENTE_CONTROLADOS))),
            "lista_controle": None if _isento_controle(nome_n) else lista,
            "recomendacoes": str(bruto.get("recomendacoes") or "").strip()[:300],
        })
    return {"itens": saida, "provedor": resp.provedor, "modelo": resp.modelo}


@router.post("/receita")
def salvar_receita(
    corpo: ReceitaSalvar,
    usuario_logado=Depends(exigir_perfil(PERFIS_CLINICOS)),
    db: Session = Depends(get_db),
):
    """Grava a receita revisada nas tabelas `prescricao` / `item_prescricao`."""
    existe = db.execute(text("SELECT 1 FROM consulta WHERE id = :i"), {"i": corpo.consulta_id}).first()
    if not existe:
        raise HTTPException(status_code=404, detail="Consulta não encontrada.")
    try:
        prescricao_id = db.execute(
            text("INSERT INTO prescricao (consulta_id, observacoes) VALUES (:c, :o) RETURNING id"),
            {"c": corpo.consulta_id, "o": corpo.observacoes},
        ).scalar_one()
        for item in corpo.itens:
            db.execute(
                text(
                    "INSERT INTO item_prescricao "
                    "(prescricao_id, medicamento, dosagem, frequencia, duracao, tipo_uso, observacoes) "
                    "VALUES (:p, :m, :d, :f, :u, :t, :o)"
                ),
                {"p": prescricao_id, "m": item.medicamento, "d": item.dosagem, "f": item.frequencia,
                 "u": item.duracao, "t": item.tipo_uso,
                 "o": _empacotar_observacoes(item.observacoes, item.recomendacoes, item.quantidade)},
            )
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Erro ao salvar receita da consulta %s", corpo.consulta_id)
        raise HTTPException(status_code=500, detail="Erro ao salvar a receita.")
    return {"mensagem": "Receita salva no prontuário.", "prescricao_id": prescricao_id}


# --------------------------------------------------------------------------- #
# Exames
# --------------------------------------------------------------------------- #
CATEGORIAS_EXAME = {"laboratorial": "LABORATORIAL", "imagem": "IMAGEM", "outro": "OUTRO"}


def _sorologia_em_semen(nome: str) -> bool:
    """RSAT/IDGA/ELISA detectam anticorpos no soro. 'RSAT em sêmen' não é teste válido: descarta."""
    n = _norm(nome)
    return (any(t in n for t in ("rsat", "idga", "elisa", "sorolog", "aglutin", "imunodifus"))
            and any(t in n for t in ("semen", "esperma", "ejaculad")))


def _garantir_triagem_brucella(exames: list, d: dict) -> list:
    """Cão com quadro reprodutivo (epididimite, orquite, piospermia, aborto, falha de concepção): garante
    a sorologia para Brucella canis (zoonose), mesmo que a IA a tenha esquecido."""
    if d.get("grupo") != "canino":
        return exames
    caso = _norm(_texto_do_caso(d))
    if not any(m in caso for m in MARCADORES_REPRODUCAO):
        return exames
    # Só dispensa a triagem se já houver SOROLOGIA (ELISA/aglutinação/IDGA); PCR ou cultura isolados não bastam.
    if any("brucel" in _norm(f'{e["nome"]} {e.get("justificativa", "")}') and any(t in _norm(e["nome"]) for t in ("sorolog", "elisa", "aglutin", "imunodifus", "idga", "rbt", "rosa bengala", "soroaglut", "rsat", "tat "))
           for e in exames):
        return exames
    exames.append({
        "nome": "Sorologia para Brucella canis",
        "categoria": "LABORATORIAL",
        "prioridade": "URGENTE",
        "justificativa": "Triagem de brucelose canina em quadro reprodutivo (zoonose); confirmar por cultura ou PCR conforme o caso.",
    })
    exames.sort(key=lambda e: 0 if e["prioridade"] == "URGENTE" else 1)
    return exames


def _garantir_lipase_pancreatica(exames: list, d: dict, limite: int) -> list:
    """Cão com dor abdominal cranial ou pancreatite citada no caso: garante a cPL, mesmo que o parecer a tenha
    esquecido. Se faltar vaga, sai o exame de menor rendimento."""
    caso = _norm(_texto_do_caso(d))
    if "dor abdominal cranial" not in caso and not ("pancreatit" in caso and "dor abdominal" in caso):
        return exames   # pancreatite só como diferencial, sem dor abdominal descrita: não força a cPL
    if any(t in _norm(e["nome"]) for e in exames for t in ("lipase", "cpl", "spec")):
        return exames
    if len(exames) >= limite:
        baixo = [i for i, e in enumerate(exames)
                 if any(t in _norm(e["nome"]) for t in ("urocultura",))]
        rotina = [i for i, e in enumerate(exames) if e["prioridade"] != "URGENTE"]
        exames.pop(baixo[-1] if baixo else (rotina[-1] if rotina else len(exames) - 1))
    exames.append({
        "nome": "Lipase pancreática específica canina (cPL)",
        "categoria": "LABORATORIAL",
        "prioridade": "ROTINA",
        "justificativa": "Auxilia no diagnóstico de pancreatite diante da dor abdominal cranial.",
    })
    return exames


def _garantir_retroviral_felino(exames: list, d: dict, limite: int) -> list:
    """Gato com efusão (pleural/abdominal) e suspeita de PIF, linfoma ou neoplasia no parecer: garante o teste
    rápido FIV/FeLV, mesmo que a IA o tenha omitido. Se faltar vaga, sai o último exame de rotina."""
    if d.get("grupo") != "felino":
        return exames
    caso = _norm(_texto_do_caso(d))
    if not any(t in caso for t in ("efusao", "derrame")):
        return exames
    caso = f" {caso} "
    if not any(t in caso for t in ("peritonite infecciosa", " pif ", "linfoma", "neoplas")):
        return exames
    if any(t in _norm(e["nome"]) for e in exames for t in ("fiv", "felv", "retrovir", "leucemia felina")):
        return exames
    if len(exames) >= limite:
        rotina = [i for i, e in enumerate(exames) if e["prioridade"] != "URGENTE"]
        exames.pop(rotina[-1] if rotina else len(exames) - 1)
    exames.append({
        "nome": "Teste rápido FIV/FeLV",
        "categoria": "LABORATORIAL",
        "prioridade": "ROTINA",
        "justificativa": "Investiga infecção por retrovírus felinos, que influencia o prognóstico e a conduta em gato com efusão e suspeita de PIF ou linfoma.",
    })
    return exames


def _garantir_parvovirose(exames: list, d: dict, limite: int) -> list:
    """Cão filhote (menos de 1 ano) com vômito, inapetência, apatia ou diarreia e parvovirose citada no parecer:
    garante o teste rápido de parvovirose, no topo da lista, mesmo que a IA o tenha omitido."""
    if d.get("grupo") != "canino":
        return exames
    idade = _idade_em_anos(d.get("idade"))
    if idade is None or idade >= 1:
        return exames
    caso = _norm(_texto_do_caso(d))
    if "parvovir" not in caso or not re.search(r"vomit|inapet|anorexia|apatia|diarre|hiporexia", caso):
        return exames
    if any("parvo" in _norm(e["nome"]) for e in exames):
        return exames
    if len(exames) >= limite:
        rotina = [i for i, e in enumerate(exames) if e["prioridade"] != "URGENTE"]
        exames.pop(rotina[-1] if rotina else len(exames) - 1)
    exames.insert(0, {
        "nome": "Teste rápido de parvovirose canina (antígeno fecal)",
        "categoria": "LABORATORIAL",
        "prioridade": "URGENTE",
        "justificativa": "Investiga parvovirose em filhote com vômito e apatia; o resultado rápido define isolamento e conduta.",
    })
    return exames


_TERMOS_APOS_ESTABILIZACAO = ("angiotomograf", "tomograf", "ressonancia", "endoscop", "biopsia", "cintilograf", "histopatolog")


def _anotar_momento(exames: list) -> list:
    """Marca quando pedir: exames de anestesia, sedação ou procedimento invasivo ficam para após a estabilização."""
    for e in exames:
        n = _norm(str(e.get("nome") or ""))
        just = _norm(str(e.get("justificativa") or ""))
        apos = any(t in n for t in _TERMOS_APOS_ESTABILIZACAO) or "apos estabiliz" in just
        e["momento"] = "APOS_ESTABILIZACAO" if apos else "AGORA"
    return exames


def _garantir_angio_shunt(exames: list, d: dict) -> list:
    """Shunt/desvio portossistêmico: a angiotomografia é o exame de planejamento vascular (após estabilização).
    Entra na lista mesmo que a IA a omita; o veterinário remove com o X se não quiser."""
    if not _suspeita_shunt(d):
        return exames
    if any(_chave_exame(e["nome"]) == "angiotomografia" for e in exames):
        return exames
    if d.get("exames_anexados") and "angiotomografia" in _feitos_no_retorno(d):
        return exames   # já pedida e com resultado no laudo anexado: não pede de novo
    return exames + [{"nome": "Angiotomografia computadorizada de abdômen", "categoria": "IMAGEM", "prioridade": "ROTINA",
                      "justificativa": "Mapeia a anatomia vascular e o trajeto do desvio portossistêmico para planejamento cirúrgico, após estabilização."}]


def _garantir_pre_anestesia_retorno(exames: list, d: dict) -> list:
    """Retorno com suspeita de shunt/hepatopatia: coagulograma e glicemia fazem parte da avaliação antes de sedação
    ou cirurgia, mesmo que a IA os omita (a regra 'só o que falta' pode deixá-los de fora)."""
    base = _norm(f"{d.get('suspeita_diagnostica') or ''} {d.get('parecer_copiloto') or ''} {d.get('queixa_principal') or ''}")
    decisao = _suspeita_shunt(d) or bool(re.search(r"hepat", base))
    logger.info("guarda pre-anestesia: shunt=%s len_suspeita=%s len_parecer=%s len_queixa=%s n_exames=%s anexados=%s retorno=%s",
                decisao, len(str(d.get('suspeita_diagnostica') or '')), len(str(d.get('parecer_copiloto') or '')),
                len(str(d.get('queixa_principal') or '')), len(exames), bool(d.get('exames_anexados')), bool(d.get('retorno_ctx')))
    if not decisao:
        return exames
    presentes = {_chave_exame(e["nome"]) for e in exames}
    feitos = _feitos_no_retorno(d) if d.get("exames_anexados") else set()
    faltam = []
    if "coagulacao" not in presentes and "coagulograma" not in presentes and "coagulograma" not in feitos:
        faltam.append({"nome": "Coagulograma (TP e TTPA)", "categoria": "LABORATORIAL", "prioridade": "ROTINA",
                       "justificativa": ("Hepatopatia reduz a síntese de fatores de coagulação: avaliar antes de sedação, anestesia ou cirurgia."
                                         if _suspeita_shunt(d) or re.search(r"hepatopat|insuficiencia hepatica|falencia hepatica", base) else
                                         "Avaliar a hemostasia antes de sedação, anestesia ou cirurgia: alterações podem vir de perda sanguínea, choque ou doença hepática.")})
    # a glicemia pode vir dentro de outro item (ex.: bioquímica sérica); só conta como presente se estiver no nome
    glicemia_no_nome = any("glicemia" in _norm(e["nome"]) or "glicose" in _norm(e["nome"]) for e in exames)
    if "glicemia" not in presentes and not glicemia_no_nome and "glicemia" not in feitos:
        faltam.append({"nome": "Glicemia (jejum e seriada)", "categoria": "LABORATORIAL", "prioridade": "ROTINA",
                       "justificativa": ("Risco de hipoglicemia em shunt e jejum pré-anestésico: avaliar antes do procedimento."
                                         if _suspeita_shunt(d) else
                                         "Risco de hipoglicemia em jejum pré-anestésico: avaliar antes do procedimento.")})
    return exames + faltam


def _garantir_exames_cardiacos(exames: list, d: dict, limite: int) -> list:
    """Gato com suspeita de cardiopatia (ex.: cardiomiopatia hipertrófica): inclui a pressão arterial sistêmica
    (hipertensão ou hipotensão podem causar ou agravar o quadro) e o NT-proBNP (biomarcador de estresse miocárdico),
    mesmo que a IA os omita. T4 total fica a critério do veterinário (útil sobretudo em gato idoso)."""
    if d.get("grupo") != "felino":
        return exames
    base = _norm(f"{d.get('suspeita_diagnostica') or ''} {d.get('parecer_copiloto') or ''}")
    if not re.search(r"cardiomiopat|cardiopat|insuficiencia cardiaca|edema pulmonar", base):
        return exames
    nomes = " | ".join(_norm(e["nome"]) for e in exames)
    faltam = []
    if not re.search(r"pressao arterial|\bpas\b|aferic\w* de pressao", nomes):
        faltam.append({
            "nome": "Aferição de pressão arterial sistêmica (Doppler)",
            "categoria": "OUTRO",
            "prioridade": "ROTINA",
            "justificativa": "Avalia hipertensão ou hipotensão sistêmica, que podem causar ou agravar a cardiopatia e a síncope, e orienta a conduta.",
        })
    if not re.search(r"probnp|biomarcador card", nomes):
        faltam.append({
            "nome": "NT-proBNP (biomarcador cardíaco)",
            "categoria": "LABORATORIAL",
            "prioridade": "ROTINA",
            "justificativa": "Marcador de estresse miocárdico: ajuda a diferenciar causa cardíaca de não cardíaca quando há suspeita de cardiopatia ou taquicardia persistente.",
        })
    # hemograma e bioquímica (função renal e eletrólitos, essenciais antes de diurético) também ficam protegidos
    protegidos = re.compile(r"eco|eletrocardio|ecg|radiograf|torac|pressao arterial|probnp|hemograma|bioquimic|eletrolit")
    for novo in faltam:
        if len(exames) >= limite:
            rotina = [i for i, e in enumerate(exames)
                      if e["prioridade"] != "URGENTE" and not protegidos.search(_norm(e["nome"]))]
            if rotina:
                exames.pop(rotina[-1])
            elif len(exames) >= limite + 1:
                break   # sem nada dispensável: aceita 1 exame acima do limite, como no check-up
        exames.append(novo)
    return exames


def _garantir_urinalise_checkup(exames: list, d: dict, limite: int) -> list:
    """Check-up preventivo de cão ou gato adulto/idoso: a urinálise faz parte do painel básico (rastreio de doença
    renal subclínica, proteinúria, infecção urinária assintomática e diabetes). Exames que dependem da região
    (hemoparasitas, dirofilariose) ficam a critério do veterinário."""
    if not d.get("solicitar_exames_preventivos") or d.get("grupo") not in ("canino", "felino"):
        return exames
    idade = _idade_em_anos(d.get("idade"))
    if idade is not None and idade < 1:
        return exames
    if any(re.search(r"urinalise|urina tipo|\beas\b|sumario de urina|exame de urina|analise de urina|urina i\b", _norm(e["nome"]))
           for e in exames):
        return exames
    if len(exames) >= limite:
        rotina = [i for i, e in enumerate(exames) if e["prioridade"] != "URGENTE"]
        exames.pop(rotina[-1] if rotina else len(exames) - 1)
    exames.append({
        "nome": "Urinálise (urina tipo I)",
        "categoria": "LABORATORIAL",
        "prioridade": "ROTINA",
        "justificativa": "Triagem preventiva: rastreia doença renal subclínica, proteinúria, infecção urinária assintomática e diabetes, complementando a bioquímica e o hemograma.",
    })
    return exames


def _garantir_exame_da_suspeita(exames: list, d: dict, limite: int) -> list:
    """Cão com suspeita de hiperadrenocorticismo: garante o teste funcional (supressão com dexametasona em
    baixa dose) dentro do limite de exames, mesmo que a IA o tenha cortado por causa do momento ideal (após
    estabilização). Se faltar vaga, sai o exame de menor rendimento."""
    if d.get("grupo") == "felino":
        return _garantir_retroviral_felino(exames, d, limite)
    if d.get("grupo") != "canino":
        return exames
    exames = _garantir_lipase_pancreatica(exames, d, limite)
    exames = _garantir_parvovirose(exames, d, limite)
    if not any(m in _norm(d.get("suspeita_diagnostica") or "") for m in ("hiperadrenocort", "cushing")):
        return exames
    if any(t in _norm(e["nome"]) for e in exames for t in ("supress", "estimul", "acth", "cortisol", "ldd")):
        return exames
    if len(exames) >= limite:
        baixo = [i for i, e in enumerate(exames)
                 if any(t in _norm(e["nome"]) for t in ("urocultura",))]
        rotina = [i for i, e in enumerate(exames) if e["prioridade"] != "URGENTE"]
        alvo = baixo[-1] if baixo else (rotina[-1] if rotina else len(exames) - 1)
        exames.pop(alvo)
    exames.append({
        "nome": "Teste de supressão por dexametasona em baixa dose",
        "categoria": "LABORATORIAL",
        "prioridade": "ROTINA",
        "justificativa": "Auxilia no diagnóstico de hiperadrenocorticismo pela dosagem de cortisol; realizar após a "
                         "estabilização do quadro inflamatório ou doloroso.",
    })
    return exames


def _texto_suspeita(d: dict) -> str:
    """Só a suspeita principal e a queixa. Diferenciais citados no parecer NÃO contam: mencionar um diagnóstico
    diferencial não é confirmá-lo, e antes disso os alertas e exames disparavam em cascata."""
    return _norm(f"{d.get('suspeita_diagnostica') or ''} {d.get('queixa_principal') or ''}")


def _suspeita_shunt(d: dict) -> bool:
    """Shunt portossistêmico / encefalopatia hepática como suspeita principal ou na queixa."""
    return bool(re.search(r"portossistem|shunt|encefalopatia hepatica|desvio portossist", _texto_suspeita(d)))


def _suspeita_lipidose(d: dict) -> bool:
    # o alerta de lipidose só vale como suspeita principal, e não quando o quadro for de shunt/encefalopatia
    return bool(re.search(r"lipidose", _texto_suspeita(d))) and not _suspeita_shunt(d)


_ALERTAS_SHUNT = [
    "Shunt portossistêmico / encefalopatia hepática suspeita: evite benzodiazepínicos (ex.: diazepam) e outros fármacos de "
    "metabolização hepática sem avaliação do veterinário; a sedação e a anestesia exigem planejamento.",
    "Fluidoterapia na insuficiência hepática: prefira NaCl 0,9% ou Plasma-Lyte; o lactato do Ringer exige cautela. "
    "Monitore a glicemia (risco de hipoglicemia) e os eletrólitos.",
]


_ALERTAS_LIPIDOSE = [
    "Lipidose hepática suspeita: o suporte nutricional enteral precoce (sonda esofágica ou nasoesofágica) faz parte do "
    "tratamento e não deve aguardar a confirmação diagnóstica; iniciar após a reidratação e a estabilização, com "
    "realimentação gradual (risco de síndrome de realimentação).",
    "Fluidoterapia na lipidose: preferir NaCl 0,9% ou Plasma-Lyte com suplementação de potássio conforme os eletrólitos; "
    "evitar Ringer com lactato e soluções com glicose, exceto se houver hipoglicemia documentada (então a glicose é indicada conforme a glicemia).",
]


def _garantir_coagulograma_hepatico(exames: list, d: dict, limite: int) -> list:
    """Punção/biópsia hepática na lista sem prova de coagulação: inclui o coagulograma (TP e TTPA), pois a própria
    justificativa da punção costuma exigi-lo. Se faltar vaga, sai o último exame de rotina que não seja a punção."""
    nomes = [_norm(e["nome"]) for e in exames]
    puncao = [i for i, n in enumerate(nomes)
              if any(t in n for t in ("paaf", "agulha fina", "biops", "puncao")) and any(t in n for t in ("hepat", "figado"))]
    if not puncao or any(t in n for n in nomes for t in ("coagul", "ttpa", "protrombina", "tempo de sangramento")):
        return exames
    if len(exames) >= limite:
        rotina = [i for i, e in enumerate(exames) if e["prioridade"] != "URGENTE" and i not in puncao]
        if not rotina:
            return exames
        exames.pop(rotina[-1])
    # recalcula a posição da punção (a lista pode ter perdido um item) e coloca o coagulograma ANTES dela
    pos = next(i for i, e in enumerate(exames)
               if any(t in _norm(e["nome"]) for t in ("paaf", "agulha fina", "biops", "puncao"))
               and any(t in _norm(e["nome"]) for t in ("hepat", "figado")))
    exames.insert(pos, {
        "nome": "Coagulograma (TP e TTPA)",
        "categoria": "LABORATORIAL",
        "prioridade": "ROTINA",
        "justificativa": "Avalia a coagulação antes da punção ou biópsia hepática; gatos com lipidose e colestase costumam ter coagulopatia responsiva à vitamina K.",
    })
    return exames


def _suspeita_esporotricose(d: dict) -> bool:
    return bool(re.search(r"esporotric|sporothrix", _norm(_texto_do_caso(d))))


def _idade_em_anos(idade) -> Optional[float]:
    m = re.search(r"\d+(?:[.,]\d+)?", str(idade or ""))
    if not m:
        return None
    v = float(m.group(0).replace(",", "."))
    return v / 12 if re.search(r"(?i)\bmes", str(idade)) else v


def _alertas_esporotricose(d: dict) -> list:
    """Esporotricose suspeita: avisos fixos (zoonose e cautela pediátrica), mesmo que a IA os esqueça."""
    if not _suspeita_esporotricose(d):
        return []
    aviso = ("ALERTA ZOONÓTICO: a esporotricose é transmissível ao ser humano. Isolar o animal de outros animais e de "
             "crianças, usar luvas ao manuseá-lo e lavar bem as mãos depois.")
    if re.search(r"arranh|mord|lesao (no|na) (braco|mao|tutor)|ferida (no|na) (braco|mao)", _norm(_texto_do_caso(d))):
        aviso += (" O tutor, que teve contato com lesão (arranhadura), deve procurar atendimento médico humano "
                  "(infectologista) imediatamente, informando a suspeita de esporotricose no animal.")
    alertas = [aviso]
    anos, peso = _idade_em_anos(d.get("idade")), d.get("peso")
    if (anos is not None and anos < 1) or (peso and float(peso) <= 2.5):
        alertas.append("Filhote: o antifúngico de escolha (itraconazol) só deve ser prescrito após a confirmação. As cápsulas "
                       "comerciais não permitem fracionamento exato nesse peso: solicitar formulação manipulada ajustada ao "
                       "peso, com monitoramento hepático rigoroso (ALT e FA) durante todo o tratamento, que dura meses.")
    alertas.append("Aviso de notificação: a esporotricose é de notificação em várias localidades, e a exigência varia conforme o estado e o município. Confirmar a norma local e, se aplicável, preencher a ficha de notificação e comunicar o Centro de Controle de Zoonoses (CCZ) ou a vigilância epidemiológica municipal. O registro também pode facilitar o acesso do tutor ao tratamento e, em alguns municípios, ao antifúngico do animal pela rede pública.")
    return alertas


def _ajustar_exames_esporotricose(exames: list, d: dict, limite: int) -> list:
    """Esporotricose suspeita: o exame inicial é a citologia por decalque (imprint); PAAF, biópsia, cultura fúngica
    e PCR não entram como primeira etapa. A citologia fica na frente (depois de um eventual exame urgente)."""
    if not _suspeita_esporotricose(d):
        return exames
    def _segunda_etapa(nome: str) -> bool:
        n = _norm(nome)
        return (any(t in n for t in ("biops", "histopatol", "paaf", "agulha fina"))
                or "pcr" in n or ("cultura" in n and ("fung" in n or "sporothrix" in n or "esporotric" in n)))
    exames = [e for e in exames if not _segunda_etapa(e["nome"])]
    citologia = None
    for e in exames:
        n = _norm(e["nome"])
        if "decalque" in n or "imprint" in n or n.startswith("citolog") or n.startswith("citopatolog"):
            citologia = e
            break
    if citologia is None:
        if len(exames) >= limite:
            rotina = [i for i, e in enumerate(exames) if e["prioridade"] != "URGENTE"]
            exames.pop(rotina[-1] if rotina else len(exames) - 1)
        citologia = {"categoria": "LABORATORIAL", "prioridade": "ROTINA"}
    else:
        exames.remove(citologia)
    citologia.update({
        "nome": "Citologia por decalque (imprint) das lesões",
        "categoria": "LABORATORIAL",
        "justificativa": "Exame inicial, rápido e de baixo custo: pesquisa de leveduras compatíveis com Sporothrix no material das lesões; se inconclusiva, solicitar cultura fúngica.",
    })
    pos = sum(1 for e in exames if e["prioridade"] == "URGENTE")
    exames.insert(pos, citologia)

    # Filhote: hemograma e bioquímica completos como linha de base antes do antifúngico (itraconazol, hepatotóxico).
    anos, peso = _idade_em_anos(d.get("idade")), d.get("peso")
    if (anos is not None and anos < 1) or (peso and float(peso) <= 2.5):
        def _avulso(n: str) -> bool:  # ALT, FA, ureia, creatinina soltos: entram na bioquímica completa
            n = _norm(n)
            return (any(t in n for t in ("alanina", "fosfatase", "ureia", "creatinina")) or n in ("alt", "fa", "alt e fa")
                    ) and "bioquim" not in n
        exames = [e for e in exames if not _avulso(e["nome"])]
        tem = lambda chave: any(chave in _norm(e["nome"]) for e in exames)
        base = []
        if not tem("hemograma"):
            base.append({"nome": "Hemograma completo", "categoria": "LABORATORIAL", "prioridade": "ROTINA",
                         "justificativa": "Linha de base em filhote antes da terapia antifúngica: avalia a série vermelha e a resposta inflamatória."})
        if not tem("bioquim"):
            base.append({"nome": "Bioquímica sérica (função hepática e renal)", "categoria": "LABORATORIAL", "prioridade": "ROTINA",
                         "justificativa": "Linha de base de ALT, FA, ureia e creatinina antes do antifúngico, que pode sobrecarregar o fígado do filhote."})
        for b in base:
            if len(exames) >= limite:
                rotina = [i for i, e in enumerate(exames) if e["prioridade"] != "URGENTE" and "decalque" not in _norm(e["nome"])]
                if not rotina:
                    break
                exames.pop(rotina[-1])
            exames.append(b)
    return exames


def _validar_estrutura_exames(dados: dict) -> dict:
    if not isinstance(dados.get("exames"), list):
        raise ValueError("JSON sem a lista 'exames'.")
    return dados


_EXAMES_CONFIRMATORIOS = ("cultura", "pcr", "histopatol", "biops", "citolog", "antibiograma")
_SUAVIZAR_CONFIRMA = (
    (re.compile(r"(?i)\bajudando a confirmar\b"), "auxiliando no diagnóstico de"),
    (re.compile(r"(?i)\bajuda a confirmar\b"), "auxilia no diagnóstico de"),
    (re.compile(r"(?i)\bconfirmando\b"), "auxiliando no diagnóstico de"),
    (re.compile(r"(?i)\bconfirmar\b"), "auxiliar no diagnóstico de"),
    (re.compile(r"(?i)\bconfirma\b"), "auxilia no diagnóstico de"),
)


def _suavizar_confirma(nome: str, justificativa: str) -> str:
    """Triagem e testes funcionais não confirmam doença sozinhos: troca 'confirma' por 'auxilia no diagnóstico
    de', exceto em exames que de fato confirmam (cultura, PCR, histopatológico, citologia)."""
    if any(t in _norm(nome) for t in _EXAMES_CONFIRMATORIOS):
        return justificativa
    for padrao, troca in _SUAVIZAR_CONFIRMA:
        justificativa = padrao.sub(troca, justificativa)
    return justificativa


def _montar_exames(dados: dict, limite: int = 8) -> list:
    exames, vistos = [], set()
    for bruto in dados["exames"][:limite]:
        if not isinstance(bruto, dict):
            continue
        nome = re.sub(r"(?i)\bcPLI\b", "cPL", re.sub(r"(?i)corticosterona", "cortisol", str(bruto.get("nome") or "").strip()[:150]))
        chave = _norm(nome)
        if not nome or chave in vistos:
            continue
        vistos.add(chave)
        categoria = CATEGORIAS_EXAME.get(_norm(bruto.get("categoria")), "OUTRO")
        prioridade = "URGENTE" if _norm(bruto.get("prioridade")) == "urgente" else "ROTINA"
        exames.append({
            "nome": nome,
            "categoria": categoria,
            "prioridade": prioridade,
            "justificativa": corrigir_siglas(_suavizar_confirma(nome, re.sub(r"(?i)corticosterona", "cortisol", re.sub(r"(?i)\s+imediat[ao]s?\b", "", re.sub(r"(?i)leucoenzimograma", "leucograma", re.sub(r"(?i)\bcPLI\b", "cPL", str(bruto.get("justificativa") or "").strip()[:300])))))),
        })
    # Urgentes primeiro, mantendo a ordem original dentro de cada grupo.
    exames.sort(key=lambda e: 0 if e["prioridade"] == "URGENTE" else 1)
    return exames


@router.post("/sugerir-exames")
def sugerir_exames(
    ctx: ContextoClinico,
    usuario_logado=Depends(exigir_perfil(PERFIS_CLINICOS)),
    db: Session = Depends(get_db),
):
    d = _carregar_contexto(db, ctx)
    _exigir_parecer(d)

    # Barragem sanitária: doença de notificação/controle oficial NÃO passa pelo LLM.
    # Só valem os exames oficiais (e nenhum preventivo/complementar fora do fluxo oficial).
    doenca = _doenca_oficial_do_caso(d, db)
    if doenca:
        logger.info("sugerir-exames: barragem aplicada (%s), LLM não consultado", doenca["nome"])
        oficiais = _montar_exames({"exames": [
            {"nome": e["nome"], "categoria": "laboratorial", "prioridade": "urgente",
             "justificativa": e["justificativa"]}
            for e in doenca["exames_lista"]
        ]}, limite=15)
        return {
            "exames": oficiais,
            "provedor": "barragem_sanitaria",
            "modelo": None,
            "doenca_oficial": doenca["nome"],
            "aviso": f"Suspeita de {doenca['nome']}: doença de notificação oficial. Somente os exames "
                     "do fluxo oficial são sugeridos; notifique o serviço veterinário oficial.",
        }

    preventivos = (
        "ATENÇÃO: O tutor solicitou check-up / exames preventivos nesta visita. "
        "Além dos exames para a suspeita principal, inclua também os exames de rotina adequados à espécie e idade.\n\n"
        if d.get("solicitar_exames_preventivos") else ""
    )

    prompt = (
        "Você é um médico veterinário clínico experiente no Brasil. Com base SOMENTE no caso "
        "abaixo, indique os exames complementares necessários para confirmar ou descartar a "
        "suspeita diagnóstica e avaliar a gravidade.\n\n"
        f"{preventivos}"
        f"CASO:\n{_texto_do_caso(d)}\n\n"
        "REGRAS OBRIGATÓRIAS:\n"
        "1. Peça só exames que mudem a conduta. Máximo de 7, do mais importante para o menos; o máximo sobe para 8 se o tutor solicitou check-up preventivo.\n"
        "1.2 COERÊNCIA COM O PARECER: inclua todos os exames que o parecer clínico recomenda (dentro do máximo) e não acrescente exame que o parecer não cite, salvo se for essencial para a segurança.\n"
        "1.15 JUSTIFICATIVA TECNICAMENTE CORRETA: a justificativa deve descrever o que o exame realmente mede (ex.: urocultura avalia o trato urinário, não \"infecção sistêmica\"; hemograma avalia resposta inflamatória e anemia, não função de órgão). Não peça o mesmo tipo de exame em vários locais (ex.: cultura de sêmen, de secreção e de urina) sem motivo clínico explícito para cada um. Não peça exame já contido em outro item (ex.: glicemia quando a bioquímica já a inclui). Não escreva que o resultado \"confirma\" a doença nem cite valores de corte (variam por laboratório): use \"sugere\" ou \"ajuda a confirmar\".\n"
        "1.28 SOROLOGIA É NO SANGUE: RSAT, IDGA e ELISA detectam anticorpos no soro; nunca peça esses testes em sêmen. Em sêmen, peça PCR, cultura ou análise/citologia, conforme o parecer. Não repita o mesmo teste em dois materiais.\n"
        "1.25 UM EXAME POR ITEM: cada item da lista é um único exame solicitável. Nunca agrupe vários exames no mesmo item (ex.: \"hemograma e bioquímica\") nem alternativas com \"ou\" (ex.: \"RSAT, IDGA, PCR ou cultura\"). Se o parecer lista mais de um método, crie um item para cada um. Os itens contam para o máximo.\n"
        "1.26 MÉTODOS ALTERNATIVOS: quando o parecer oferecer métodos alternativos para o mesmo fim (\"X ou Y\"), peça só o principal, mesmo que o parecer os liste separadamente; cite o segundo na justificativa como \"se positivo, confirmar por Y\", sem criar item.\n"
        "1.27 PRIORIDADE: URGENTE só quando o parecer descreve risco imediato ou instabilidade (desidratação, choque, dor intensa, dispneia, hemorragia, suspeita que muda a conduta nas próximas horas). Em paciente estável, com doença crônica ou investigação de rotina, TODOS os exames são ROTINA, inclusive o exame que confirma a suspeita principal. Nunca marque mais de UM exame como URGENTE.\n"
        "1.29 VERBOS DA JUSTIFICATIVA: exame de triagem ou teste funcional \"auxilia no diagnóstico\" ou \"investiga\"; só use \"confirma\" para exame que de fato confirma (cultura, PCR, histopatológico). Nunca escreva que um teste de supressão, de estimulação, hemograma ou bioquímica \"confirma\" a doença.\n"
        "1.30 CORTISOL: em cães e gatos o hormônio dosado em testes de supressão e de estimulação é o CORTISOL; nunca escreva \"corticosterona\". Teste de supressão por dexametasona e teste de estimulação com ACTH são alternativas para o mesmo fim: inclua apenas um, o que o parecer apresentar primeiro.\n"
        "1.31 EXAME CONDICIONAL: exame escrito no parecer com condição entre parênteses (ex.: \"cultura e antibiograma do líquido (se houver suspeita de piotórax)\") NÃO entra na lista; ele jamais pode ocupar o lugar de um exame que o parecer pede sem condição (ex.: testes de FIV/FeLV). NÃO inclua exame que o parecer só indica \"se os exames iniciais forem inconclusivos\", \"se necessário\", \"considerar\" ou \"caso persista\". Inclua apenas os exames a serem feitos agora.\n"
        "1.33 PRIORIDADE E TERMOS: o item URGENTE só pode ser exame cujo resultado muda a conduta nas próximas horas segundo o parecer; imagem de rotina não é urgente. Use somente nomes de exames e termos consagrados na justificativa (nunca crie termos como \"leucoenzimograma\"; o hemograma avalia anemia e leucograma).\n"
        "1.35 EXAME DA SUSPEITA PRINCIPAL: o exame que investiga a SUSPEITA PRINCIPAL (ex.: teste de supressão por dexametasona na suspeita de hiperadrenocorticismo) entra obrigatoriamente dentro do máximo, mesmo que o parecer peça para realizá-lo depois (nesse caso, só marque o momento na justificativa). Se faltar vaga, corte antes os exames de menor rendimento (ex.: relação proteína/creatinina urinária, urocultura de rotina), nunca o exame da suspeita.\n"
        "1.34 NOME DA LIPASE: escreva \"Lipase pancreática específica canina (cPL)\"; nunca \"cPLI\". Não repita no limite de itens exames já cobertos pela bioquímica.\n"
        "1.32 MOMENTO DO EXAME: se o parecer condiciona o momento do exame (ex.: teste endócrino \"após a estabilização\" do quadro inflamatório ou doloroso), a justificativa deve registrar isso em poucas palavras (ex.: \"realizar após estabilização do quadro\"). Não escreva \"agudo\" ou \"crônico\" se o parecer não usou.\n"
        "1.36 EXAMES OFTÁLMICOS: se o parecer pedir exames oculares, liste-os na ORDEM DE EXECUÇÃO: 1º teste lacrimal de Schirmer (antes de qualquer colírio, anestésico ou fluoresceína), 2º teste de fluoresceína, 3º tonometria (usa anestésico tópico; em córnea ulcerada, prefira tonômetro de rebote), 4º citologia de superfície ocular, 5º biomicroscopia/oftalmoscopia. Registre na justificativa o momento quando importar (ex.: \"realizar antes de qualquer colírio\"). Respeite o limite de exames e a regra 1.35.\n"
        "1.3 TEMPERATURA: use o mesmo termo do parecer para a temperatura (ex.: \"elevação leve da temperatura\") e não escreva \"febre\" ou \"quadro febril\" quando o parecer não usou.\n"
        "1.1 ESPECIFICIDADE: cada exame deve ter alvo claro no próprio nome (ex.: \"PCR para Leptospira spp.\", \"RSAT para Brucella canis\"; nunca \"RSAT\" sozinho nem \"PCR para patógenos comuns\"). É proibido pedir painéis genéricos ou exames de baixo rendimento para a suspeita (ex.: perfil hormonal sem suspeita endócrina). Não peça exame de confirmação cuja única função seja repetir outro já pedido; exame de segunda linha (ex.: PCR após cultura negativa) só se a justificativa disser quando solicitá-lo.\n"
        "2. Não repita exames que já constam como anexados, a menos que precisem ser repetidos "
        "(explique na justificativa).\n"
        "2.1 RETORNO: se o caso traz RETORNO / REAVALIAÇÃO com laudos anexados, os exames já pedidos foram REALIZADOS e o parecer descreve os resultados: NUNCA os peça de novo, mesmo com outro nome. "
        "Peça somente o que ainda falta e muda a conduta (ex.: coagulograma e glicemia antes de qualquer cirurgia ou sedação em hepatopata; "
        "exame de controle quando o parecer o indicar). Se nada falta, devolva a lista vazia.\n"
        "3. MEDICINA VETERINÁRIA (NÃO HUMANA): Respeite a fisiologia da espécie. É expressamente proibido pedir exames "
        "próprios da medicina humana (ex.: teste de intolerância à lactose em gato adulto; nessa situação o diagnóstico é clínico). "
        "Adeque os exames à espécie.\n"
        "4. categoria: \"LABORATORIAL\", \"IMAGEM\" ou \"OUTRO\". prioridade: \"URGENTE\" (precisa ser feito já) ou \"ROTINA\".\n"
        "4.1 AVALIAÇÃO PRÉ-AINE: se o parecer indicar AINE (meloxicam, carprofeno etc.), inclua a bioquímica sérica (função renal e hepática), salvo se o exame já constar como anexado.\n"
        "5. justificativa: uma frase clínica curta ligando o exame ao caso, sem conduta (isolamento, tratamento, orientação ao tutor). SILÊNCIO ESTRUTURAL: PROIBIDO meta-comentários. Não escreva 'A IA sugere' ou 'Solicitado para'. Vá direto ao ponto.\n"
        "6. EMBASAMENTO CIENTÍFICO: A escolha dos exames solicitados deve basear-se OBRIGATORIAMENTE nestas fontes oficiais: "
        "'MSD / Merck Veterinary Manual' (clínica geral); 'Cornell eClinPath' (patologia laboratorial); 'Embrapa' "
        "(animais de produção); e 'ExoCalc', 'Avian Exotics' ou 'Animal Diversity Web' (aves, exóticos e silvestres). "
        "Nunca utilize raciocínio da medicina humana.\n"
        "7. Se nenhum exame for necessário, devolva a lista vazia. Não escreva nada fora do JSON.\n\n"
        "FORMATO (JSON):\n"
        "{\"exames\": [{\"nome\": \"Hemograma completo\", \"categoria\": \"LABORATORIAL\", "
        "\"prioridade\": \"URGENTE\", \"justificativa\": \"Suspeita de infecção e estadiamento de anemia.\"}]}"
    )
    
    try:
        resp = gerar_json(db, prompt, validar=_validar_estrutura_exames, timeout=TIMEOUT_ATENDIMENTO_SEGUNDOS)
    except IAIndisponivelError as exc:
        _erro_ia(exc)

    exames_ia = [e for e in _montar_exames(resp.dados, limite=MAX_EXAMES_CHECKUP if d.get("solicitar_exames_preventivos") else MAX_EXAMES)
                 if not _sorologia_em_semen(e["nome"])]
    exames_ia, ja_realizados = _remover_exames_ja_realizados(exames_ia, d)
    logger.info("diag exames: consulta=%s laudo_no_contexto=%s pedidos_anteriores=%s feitos=%s retirados=%s",
                d.get("consulta_id"), bool(d.get("exames_anexados")), len(_exames_ja_pedidos(d)),
                sorted(_feitos_no_retorno(d)) if d.get("exames_anexados") else None, ja_realizados)
    exames_ia = _garantir_pre_anestesia_retorno(exames_ia, d)
    exames_ia = _garantir_angio_shunt(exames_ia, d)
    aviso = "Sugestão gerada por IA. O veterinário decide quais exames solicitar."
    if ja_realizados:
        aviso = ("Retorno com laudo anexado: não foram sugeridos de novo os exames já pedidos antes (" + "; ".join(ja_realizados)
                 + "). Se algum não foi realizado, adicione-o manualmente. " + aviso)
    elif d.get("retorno_ctx") and not exames_ia:
        aviso = "Retorno: nenhum exame adicional é necessário pelo parecer."
    if ja_realizados:
        resposta_exames = _anotar_momento(exames_ia)   # sem os 'garantidos': eles poderiam reinserir o exame já feito
        return _corrigir_acentos({"exames": resposta_exames, "ja_realizados": ja_realizados, "provedor": resp.provedor,
                "modelo": resp.modelo, "aviso": aviso})
    resp_final = {
        # por último: o guarda pré-anestésico não pode ser removido pelas vagas dos guardas anteriores (idempotente)
        "exames": _garantir_pre_anestesia_retorno(_garantir_exames_cardiacos(_garantir_urinalise_checkup(_garantir_coagulograma_hepatico(_ajustar_exames_esporotricose(_garantir_exame_da_suspeita(
            _garantir_triagem_brucella(exames_ia, d), d, MAX_EXAMES_CHECKUP if d.get("solicitar_exames_preventivos") else MAX_EXAMES),
            d, MAX_EXAMES_CHECKUP if d.get("solicitar_exames_preventivos") else MAX_EXAMES),
            d, MAX_EXAMES_CHECKUP if d.get("solicitar_exames_preventivos") else MAX_EXAMES),
            d, MAX_EXAMES_CHECKUP if d.get("solicitar_exames_preventivos") else MAX_EXAMES),
            d, MAX_EXAMES_CHECKUP if d.get("solicitar_exames_preventivos") else MAX_EXAMES), d),
        "provedor": resp.provedor,
        "modelo": resp.modelo,
        "aviso": aviso,
    }
    resp_final["exames"] = _anotar_momento(resp_final["exames"])
    return _corrigir_acentos(resp_final)


# --------------------------------------------------------------------------- #
# Solicitação de exames: salvar e histórico por paciente
# --------------------------------------------------------------------------- #
class ExameSalvar(BaseModel):
    nome: str = Field(..., min_length=1, max_length=150)
    categoria: Optional[str] = Field("OUTRO", max_length=20)
    prioridade: Optional[str] = Field("ROTINA", max_length=10)
    justificativa: Optional[str] = Field(None, max_length=300)


class ExamesSalvar(BaseModel):
    consulta_id: int
    exames: List[ExameSalvar] = Field(..., min_length=1, max_length=30)


@router.post("/exames")
def salvar_exames(
    corpo: ExamesSalvar,
    usuario_logado=Depends(exigir_perfil(PERFIS_CLINICOS)),
    db: Session = Depends(get_db),
):
    """Grava a solicitação de exames (um 'lote') em `solicitacao_exame`."""
    existe = db.execute(text("SELECT 1 FROM consulta WHERE id = :i"), {"i": corpo.consulta_id}).first()
    if not existe:
        raise HTTPException(status_code=404, detail="Consulta não encontrada.")
    lote = str(uuid.uuid4())
    try:
        for ex in corpo.exames:
            categoria = (ex.categoria or "").upper()
            prioridade = (ex.prioridade or "").upper()
            db.execute(
                text(
                    "INSERT INTO solicitacao_exame "
                    "(consulta_id, lote, nome_exame, categoria, prioridade, justificativa) "
                    "VALUES (:c, :l, :n, :cat, :pri, :j)"
                ),
                {
                    "c": corpo.consulta_id, "l": lote, "n": ex.nome.strip(),
                    "cat": categoria if categoria in CATEGORIAS_EXAME.values() else "OUTRO",
                    "pri": prioridade if prioridade in ("URGENTE", "ROTINA") else "ROTINA",
                    "j": (ex.justificativa or "").strip() or None,
                },
            )
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Erro ao salvar exames da consulta %s", corpo.consulta_id)
        raise HTTPException(status_code=500, detail="Erro ao salvar a solicitação de exames.")
    return {"mensagem": "Solicitação de exames salva no prontuário.", "lote": lote}


ROTULO_USO_CLINICO = TIPO_USO_ROTULO["CLINICA"]
OBS_APLICACOES_CLINICA = "Aplicações realizadas na clínica (registro do prontuário; não entregue ao tutor)."


class AplicacoesClinicaSalvar(BaseModel):
    consulta_id: int
    itens: List[ItemReceita] = Field(default_factory=list, max_length=30)


@router.post("/aplicacoes-clinica")
def salvar_aplicacoes_clinica(
    corpo: AplicacoesClinicaSalvar,
    usuario_logado=Depends(exigir_perfil(PERFIS_CLINICOS)),
    db: Session = Depends(get_db),
):
    """Grava no prontuário as medicações aplicadas NA CLÍNICA (alimentam a cobrança ao finalizar).
    Substitui o registro anterior de aplicações do mesmo atendimento (lista vazia = limpa)."""
    existe = db.execute(text("SELECT status FROM consulta WHERE id = :i"), {"i": corpo.consulta_id}).first()
    if not existe:
        raise HTTPException(status_code=404, detail="Consulta não encontrada.")
    _perfil = usuario_logado.get("perfil") if isinstance(usuario_logado, dict) else getattr(usuario_logado, "perfil", "")
    if existe[0] in ("Aguardando Pagamento", "Finalizado") and str(getattr(_perfil, "value", _perfil) or "").upper() != "ADMIN":
        raise HTTPException(status_code=409, detail="Atendimento finalizado: o prontuário está travado.")
    try:
        antigas = {"c": corpo.consulta_id, "o": OBS_APLICACOES_CLINICA}
        db.execute(text("DELETE FROM item_prescricao WHERE prescricao_id IN "
                        "(SELECT id FROM prescricao WHERE consulta_id = :c AND observacoes = :o)"), antigas)
        db.execute(text("DELETE FROM prescricao WHERE consulta_id = :c AND observacoes = :o"), antigas)
        validos = [i for i in corpo.itens if i.medicamento.strip()]
        prescricao_id = None
        if validos:
            prescricao_id = db.execute(
                text("INSERT INTO prescricao (consulta_id, observacoes) VALUES (:c, :o) RETURNING id"),
                {"c": corpo.consulta_id, "o": OBS_APLICACOES_CLINICA}).scalar_one()
            for item in validos:
                db.execute(
                    text("INSERT INTO item_prescricao (prescricao_id, medicamento, dosagem, frequencia, duracao, tipo_uso, observacoes) "
                         "VALUES (:p, :m, :d, :f, :u, :t, :o)"),
                    {"p": prescricao_id, "m": item.medicamento.strip(), "d": item.dosagem, "f": item.frequencia,
                     "u": item.duracao, "t": ROTULO_USO_CLINICO,
                     "o": _empacotar_observacoes(item.observacoes, item.recomendacoes, item.quantidade)})
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Erro ao salvar aplicações na clínica da consulta %s", corpo.consulta_id)
        raise HTTPException(status_code=500, detail="Erro ao salvar as aplicações na clínica.")
    return {"mensagem": "Aplicações na clínica registradas no prontuário.", "prescricao_id": prescricao_id, "total": len(validos)}


@router.get("/aplicacoes-clinica/{consulta_id}")
def listar_aplicacoes_clinica(
    consulta_id: int,
    usuario_logado=Depends(exigir_perfil(PERFIS_CLINICOS)),
    db: Session = Depends(get_db),
):
    rows = db.execute(
        text("SELECT ip.medicamento, ip.dosagem, ip.frequencia, ip.duracao, ip.observacoes FROM item_prescricao ip "
             "JOIN prescricao p ON p.id = ip.prescricao_id WHERE p.consulta_id = :c AND p.observacoes = :o ORDER BY ip.id"),
        {"c": consulta_id, "o": OBS_APLICACOES_CLINICA}).mappings().all()
    out = []
    for r in rows:
        item = {k: r[k] for k in ("medicamento", "dosagem", "frequencia", "duracao")}
        item.update(_desempacotar_observacoes(r["observacoes"]))
        item["tipo_uso"] = "CLINICA"
        out.append(item)
    return out


def _iso(valor):
    return valor.isoformat() if hasattr(valor, "isoformat") else valor


@router.get("/pedidos-exames")
def listar_pedidos_exames(
    dias: int = 90,
    incluir_substituidos: bool = False,
    limite: int = 300,
    usuario_logado=Depends(exigir_perfil(PERFIS_CLINICOS)),
    db: Session = Depends(get_db),
):
    """
    Pedidos de exames de TODOS os pacientes (um pedido = um 'lote' de `solicitacao_exame`).
    `dias` = 0 traz todo o período. Por padrão só entra o pedido VIGENTE de cada atendimento
    (o último lote; os anteriores foram substituídos quando o veterinário gerou de novo).
    """
    dias = max(0, min(int(dias), 3650))
    limite = max(1, min(int(limite), 1000))
    linhas = db.execute(
        text(
            "SELECT se.id, se.consulta_id, se.lote, se.nome_exame, se.categoria, se.prioridade, se.justificativa, "
            "       se.data_solicitacao, "
            "       (se.lote IS NOT DISTINCT FROM (SELECT s2.lote FROM solicitacao_exame s2 WHERE s2.consulta_id = se.consulta_id "
            "                                       ORDER BY s2.data_solicitacao DESC, s2.id DESC LIMIT 1)) AS vigente, "
            "       c.codigo AS consulta_codigo, a.id AS animal_id, a.nome AS animal_nome, a.codigo AS animal_codigo, "
            "       a.especie, t.nome AS tutor_nome, u.nome AS vet_nome, u.crmv AS vet_crmv "
            "FROM solicitacao_exame se JOIN consulta c ON c.id = se.consulta_id "
            "LEFT JOIN animal a ON a.id = c.animal_id LEFT JOIN tutor t ON t.id = a.tutor_id "
            "LEFT JOIN usuario u ON u.id = c.usuario_id "
            "WHERE (:d = 0 OR se.data_solicitacao >= now() - make_interval(days => :d)) "
            "ORDER BY se.data_solicitacao DESC, se.id"
        ),
        {"d": dias},
    ).mappings().all()

    pedidos: dict = {}
    for r in linhas:
        if not r["vigente"] and not incluir_substituidos:
            continue
        chave = str(r["lote"])
        p = pedidos.get(chave)
        if p is None:
            if len(pedidos) >= limite:
                continue
            p = pedidos[chave] = {
                "lote": chave, "consulta_id": r["consulta_id"],
                "consulta_codigo": r["consulta_codigo"] or f"CNS-{r['consulta_id']:04d}",
                "data": _iso(r["data_solicitacao"]), "vigente": bool(r["vigente"]),
                "animal_id": r["animal_id"], "animal_nome": r["animal_nome"], "animal_codigo": r["animal_codigo"],
                "especie": r["especie"], "tutor_nome": r["tutor_nome"],
                "veterinario_nome": r["vet_nome"], "veterinario_crmv": r["vet_crmv"], "itens": [],
            }
        p["itens"].append({"nome": r["nome_exame"], "categoria": r["categoria"],
                           "prioridade": r["prioridade"], "justificativa": r["justificativa"]})
    return list(pedidos.values())


@router.get("/historico/{animal_id}")
def historico_do_paciente(
    animal_id: int,
    usuario_logado=Depends(exigir_perfil(PERFIS_CLINICOS)),
    db: Session = Depends(get_db),
):
    """
    Receitas e solicitações de exame do paciente, agrupadas por atendimento
    (os 50 atendimentos mais recentes). Só entram atendimentos que tenham receita ou exames.
    """
    if not db.execute(text("SELECT 1 FROM animal WHERE id = :i"), {"i": animal_id}).first():
        raise HTTPException(status_code=404, detail="Paciente (animal) não encontrado.")

    consultas = db.execute(
        text(
            "SELECT id, codigo, data_consulta, suspeita_diagnostica, peso_atendimento, usuario_id "
            "FROM consulta WHERE animal_id = :a ORDER BY data_consulta DESC, id DESC LIMIT 50"
        ),
        {"a": animal_id},
    ).mappings().all()
    if not consultas:
        return []

    ids = [c["id"] for c in consultas]
    por_consulta = {
        c["id"]: {
            "consulta_id": c["id"],
            "codigo": c["codigo"] or f"CNS-{c['id']:04d}",
            "data_consulta": _iso(c["data_consulta"]),
            "suspeita_diagnostica": c["suspeita_diagnostica"],
            "usuario_id": c["usuario_id"],
            "peso_atendimento": float(c["peso_atendimento"]) if c["peso_atendimento"] is not None else None,
            "receitas": [],
            "exames": [],
        }
        for c in consultas
    }

    receitas = db.execute(
        text("SELECT id, consulta_id, data_prescricao, observacoes FROM prescricao "
             "WHERE consulta_id IN :ids ORDER BY data_prescricao DESC, id DESC")
        .bindparams(bindparam("ids", expanding=True)),
        {"ids": ids},
    ).mappings().all()
    itens_por_receita: dict = {}
    if receitas:
        itens = db.execute(
            text("SELECT prescricao_id, medicamento, dosagem, frequencia, duracao, tipo_uso, observacoes "
                 "FROM item_prescricao WHERE prescricao_id IN :ids ORDER BY id")
            .bindparams(bindparam("ids", expanding=True)),
            {"ids": [r["id"] for r in receitas]},
        ).mappings().all()
        for item in itens:
            registro = {k: item[k] for k in ("medicamento", "dosagem", "frequencia", "duracao", "tipo_uso")}
            registro.update(_desempacotar_observacoes(item["observacoes"]))
            itens_por_receita.setdefault(item["prescricao_id"], []).append(registro)
    for r in receitas:
        por_consulta[r["consulta_id"]]["receitas"].append({
            "id": r["id"],
            "data": _iso(r["data_prescricao"]),
            "observacoes": r["observacoes"],
            "itens": itens_por_receita.get(r["id"], []),
        })

    exames = db.execute(
        text("SELECT consulta_id, lote, nome_exame, categoria, prioridade, justificativa, data_solicitacao "
             "FROM solicitacao_exame WHERE consulta_id IN :ids ORDER BY data_solicitacao DESC, id")
        .bindparams(bindparam("ids", expanding=True)),
        {"ids": ids},
    ).mappings().all()
    lotes: dict = {}
    for e in exames:
        bloco = por_consulta[e["consulta_id"]]
        lote = lotes.get(str(e["lote"]))
        if lote is None:
            lote = {"lote": str(e["lote"]), "data": _iso(e["data_solicitacao"]), "itens": []}
            lotes[str(e["lote"])] = lote
            bloco["exames"].append(lote)
        lote["itens"].append({
            "nome": e["nome_exame"], "categoria": e["categoria"],
            "prioridade": e["prioridade"], "justificativa": e["justificativa"],
        })

    return [b for b in por_consulta.values() if b["receitas"] or b["exames"]]