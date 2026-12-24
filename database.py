from dotenv import load_dotenv
import os
import pymysql
from pymysql.cursors import DictCursor

load_dotenv()


class MySQLDatabase:
    def __init__(self):
        self.environment = os.getenv("ENVIRONMENT")
        self.use_tunnel = self.environment == "local"
        self.ssh_host = os.getenv("SSH_HOST")
        self.ssh_username = os.getenv("SSH_USERNAME")
        self.ssh_password = os.getenv("SSH_PASSWORD")
        self.mysql_host = os.getenv("MYSQL_HOST")
        self.mysql_user = os.getenv("MYSQL_USER")
        self.mysql_password = os.getenv("MYSQL_PASSWORD")
        self.database = os.getenv("MYSQL_DATABASE")
        self.tunnel = None
        self.connection = None
        self.cursor = None

    def connect(self, as_dict=False):
        if self.use_tunnel:
            import sshtunnel
            self.tunnel = sshtunnel.SSHTunnelForwarder(
                (self.ssh_host),
                ssh_username=self.ssh_username,
                ssh_password=self.ssh_password,
                remote_bind_address=(self.mysql_host, 3306)
            )
            self.tunnel.start()
            host = "localhost"
            port = self.tunnel.local_bind_port
        else:
            host = self.mysql_host
            port = 3306

        self.connection = pymysql.connect(
            host=host,
            user=self.mysql_user,
            password=self.mysql_password,
            database=self.database,
            port=port
        )
        if as_dict:
            self.cursor = self.connection.cursor(DictCursor)
        else:
            self.cursor = self.connection.cursor()

    def execute_query(self, query, parameters=None, commit=False, cursor_class=None):
        try:
            self.cursor.execute(query, parameters)
            if commit:
                self.connection.commit()
            return self.cursor.fetchall()
        except Exception as e:
            print(f"[ERROR] Query failed: {e}")
            return None

    def close_connection(self):
        if self.cursor:
            self.cursor.close()
        if self.connection:
            self.connection.close()
        if self.tunnel and self.tunnel.is_active:
            self.tunnel.stop()


if __name__ == "__main__":
    db = MySQLDatabase()
    db.connect(as_dict=True)
    test = db.execute_query("SELECT * FROM tasks WHERE end_date IS NULL;")
    print(test)
    db.close_connection()
