import unittest
from unittest.mock import Mock

from backend.qlik_script_parser import parse_qlik_load_script
from backend.sql_migration import extract_sql_generation_plan, request_migration


class LoadOnlySqlGenerationTests(unittest.TestCase):
    def test_simple_load_block(self):
        script = """
        Customers:
        LOAD
            [Customer Number],
            Customer,
            Region
        FROM CustomerMaster;
        """
        plan = extract_sql_generation_plan(script)
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0]["fields"], ["[Customer Number]", "Customer", "Region"])
        self.assertEqual(plan[0]["source_tables"], ["CustomerMaster"])

    def test_load_with_resident(self):
        script = """
        SalesTemp:
        LOAD CustomerID, SalesAmount
        FROM [lib://sales.qvd];

        SalesSummary:
        LOAD CustomerID, Sum(SalesAmount) AS TotalSales
        RESIDENT SalesTemp
        GROUP BY CustomerID;
        """
        plan = extract_sql_generation_plan(script)
        self.assertEqual(len(plan), 2)
        self.assertIn("SalesTemp", plan[1]["source_tables"])
        self.assertIn("CustomerID", plan[1]["fields"][0])
        self.assertIn("GROUP BY", plan[1]["raw"].upper())

    def test_load_with_where(self):
        script = """
        ActiveCustomers:
        LOAD CustomerID, CustomerName
        FROM Customers
        WHERE Status = 'Active';
        """
        plan = extract_sql_generation_plan(script)
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0]["filters"], ["Status = 'Active'"])

    def test_load_with_nested_expression_fields(self):
        script = """
        Budget:
        LOAD
            Region & '_' & Date(Addmonths(Month, 12), 'YYYYMM') as MonthlyRegionKey,
            Budget as [Budget Amount]
        FROM Budget;
        """
        plan = extract_sql_generation_plan(script)
        self.assertEqual(len(plan), 1)
        self.assertEqual(
            plan[0]["fields"],
            [
                "Region & '_' & Date(Addmonths(Month, 12), 'YYYYMM') as MonthlyRegionKey",
                "Budget as [Budget Amount]",
            ],
        )
        self.assertEqual(plan[0]["source_tables"], ["Budget"])

    def test_join_load(self):
        script = """
        Customers:
        LOAD CustID, CustName
        FROM Customers;

        LEFT JOIN (Customers)
        LOAD CustID, CustAddress
        FROM Addresses;
        """
        plan = extract_sql_generation_plan(script)
        self.assertEqual(len(plan), 2)
        self.assertEqual(plan[1]["joinType"], "JOIN")
        self.assertIn("Customers", plan[1]["source_tables"])
        self.assertIn("Addresses", plan[1]["source_tables"])

    def test_preceding_load_chain(self):
        script = """
        Temp:
        LOAD A, B
        FROM SourceA;

        Final:
        LOAD A, Sum(B) AS TotalB
        RESIDENT Temp
        GROUP BY A;
        """
        plan = extract_sql_generation_plan(script)
        self.assertEqual(len(plan), 2)
        self.assertEqual(plan[0]["table"], "Temp")
        self.assertEqual(plan[1]["table"], "Final")

    def test_metadata_only_returns_no_sql(self):
        metadata_only = '{"qInfo":{"qId":"XFhtUb","qType":"dimension"},"qDim":{"qFieldDefs":["Sales Rep Name"]}}'
        ai = Mock(side_effect=AssertionError("AI should not be called for metadata-only content"))
        result = request_migration(ai, metadata_only)
        self.assertEqual(result, "")
        ai.assert_not_called()

    def test_set_let_only_returns_no_sql(self):
        script = "SET vToday = Today();\nLET vRegion = 'North';"
        ai = Mock(side_effect=AssertionError("AI should not be called for SET/LET-only content"))
        result = request_migration(ai, script)
        self.assertEqual(result, "")
        ai.assert_not_called()

    def test_select_only_returns_no_sql(self):
        script = "SQL SELECT * FROM Customers;"
        ai = Mock(side_effect=AssertionError("AI should not be called for SELECT-only content"))
        result = request_migration(ai, script)
        self.assertEqual(result, "")
        ai.assert_not_called()

    def test_parser_only_counts_load_blocks(self):
        metadata_only = '{"qInfo":{"qId":"XFhtUb","qType":"dimension"},"qDim":{"qFieldDefs":["Sales Rep Name"]}}'
        parsed = parse_qlik_load_script(metadata_only)
        self.assertEqual(parsed["loadBlocks"], [])
        self.assertEqual(parsed["statements"], [])


if __name__ == "__main__":
    unittest.main()
