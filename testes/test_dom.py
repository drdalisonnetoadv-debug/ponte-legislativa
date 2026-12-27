"""Testes do Diário Oficial de Manaus, com um servidor local que imita a lista de edições.

As páginas abaixo são fictícias; seguem a estrutura usada pelo raspador do projeto Querido Diário.
"""
import os
import sys
import tempfile
import threading
import unittest
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ponte  # noqa: E402


def linha(data, titulo, href):
    return f'<tr><td><span>{data}</span></td><td>{titulo}</td><td><a href="{href}">Baixar</a></td></tr>'


def pagina(linhas, proxima=None):
    nav = f'<ul><li class="next"><a href="{proxima}">Próximo</a></li></ul>' if proxima else ""
    return ('<table class="listing"><thead><tr><th>Data</th><th>Arquivo</th></tr></thead><tbody>'
            + "".join(linhas) + f"</tbody></table>{nav}<a href='/rodape'>x</a>")


PAGINAS = {
    "/lista": pagina([linha("23/12/2026", "Edição 6460 de 23.12.2026", "/pdf/a.pdf"),
                      linha("22/12/2026", "dom20266459eex.pdf", "/pdf/b.pdf")], "/lista?p=2"),
    "/lista?p=2": pagina([linha("21/12/2026", "dom20266458cad1.pdf", "/pdf/c.pdf"),
                          linha("01/12/2026", "Edição 6440 antiga", "/pdf/d.pdf")], "/nao-deve-abrir"),
    "/mudou": "<html><body><div>Novo site</div></body></html>",
}


class Servidor(BaseHTTPRequestHandler):
    def do_GET(self):
        corpo = PAGINAS.get(self.path)
        self.send_response(200 if corpo else 404)
        self.end_headers()
        self.wfile.write((corpo or "").encode())

    def log_message(self, *a):
        pass


class TesteDom(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), Servidor)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def ler(self, caminho, **cfg):
        return list(ponte.fonte_dom({"base": self.base + caminho, **cfg}, date(2026, 12, 20), date(2026, 12, 27)))

    def test_pagina_e_para_na_janela(self):
        r = self.ler("/lista")
        self.assertEqual([x["numero"] for x in r], ["6460", "6459", "6458"])
        self.assertEqual(r[0]["ultima_data"], "2026-12-23")
        self.assertEqual(r[0]["url"], self.base + "/pdf/a.pdf")
        self.assertEqual([("extra" in x["identificacao"]) for x in r], [False, True, False])

    def test_limite(self):
        self.assertEqual(len(self.ler("/lista", max_materias_por_execucao=1)), 1)

    def test_formato_mudou_vira_erro(self):
        with self.assertRaises(RuntimeError):
            self.ler("/mudou")

    def test_rodada_completa_sem_duplicar(self):
        antes = ponte.DB_PATH, ponte.SAIDA
        with tempfile.TemporaryDirectory() as tmp:
            ponte.DB_PATH, ponte.SAIDA = os.path.join(tmp, "p.db"), os.path.join(tmp, "saida")
            try:
                cfg = {"janela_inicial_dias": 36500, "fontes": {"dom": {"nome": "DOM", "base": self.base + "/lista",
                                                                         "dias_releitura": 36500,
                                                                         "max_materias_por_execucao": 3}}}
                self.assertEqual(len(ponte.rodada(cfg)), 3)
                self.assertEqual(len(ponte.rodada(cfg)), 0)
                with open(os.path.join(ponte.SAIDA, "painel.html"), encoding="utf-8") as f:
                    self.assertIn("DOM 6460", f.read())
            finally:
                ponte.DB_PATH, ponte.SAIDA = antes


if __name__ == "__main__":
    unittest.main()
