The ZEO test of a duplicate scan longer than the lease starts the second
writer only once the first has bound the store and holds a lease that has not
expired. A binding longer than the lease let the lease expire, and the second
writer took it over before the scan began. The slow-scan writer mode now binds
slowly too, and the test checks that the binding outlasted the lease.
