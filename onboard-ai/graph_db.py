# onboard-ai/graph_db.py
import os
from neo4j import GraphDatabase

class GraphDB:
    """A singleton class to manage the Neo4j database connection driver."""
    def __init__(self):
        # Fetch credentials from environment variables
        uri = os.environ.get("NEO4J_URI", "bolt://neo4j:7687")
        user = os.environ.get("NEO4J_USER", "neo4j")
        password = os.environ.get("NEO4J_PASSWORD", "password")

        # Initialize the Neo4j driver
        self._driver = GraphDatabase.driver(uri, auth=(user, password))
        print("Neo4j Driver Initialized.")

    def close(self):
        """Closes the database connection driver."""
        if self._driver:
            self._driver.close()
            print("Neo4j Driver Closed.")

    def query(self, query, parameters=None):
        """
        Executes a Cypher query against the database.
        
        Args:
            query (str): The Cypher query to execute.
            parameters (dict, optional): Parameters to pass to the query.

        Returns:
            list: A list of records as a result of the query.
        """
        with self._driver.session() as session:
            result = session.run(query, parameters)
            return [record.data() for record in result]

# Create a single, shared instance of the database connector
db = GraphDB()